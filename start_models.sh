#!/usr/bin/env bash
# start_models.sh - run Bonsai 27B (the brain) and GUI-Owl (the eyes) on one 8 GB GPU.
#
#   ./start_models.sh          start all four
#   ./start_models.sh stop     stop all four
#   ./start_models.sh status   show what's running and the VRAM use
#
# 1. Bonsai (the brain) first, every layer on the GPU (~36 tok/s). Backs off layers if it must.
# 2. Qwen3-TTS (the voice) on the GPU (~7x faster than real time), with a smaller cache
#    (QWENTTS_CTX=1024, patched into qwentts.cpp). Falls back to the CPU's fast cores if needed.
# 3. GUI-Owl (the eyes) fully on the CPU, brain and vision. That frees ~2.4 GB of VRAM for the
#    voice; tasks and "/" questions stay fast enough.
# 4. Nemotron 3 ASR (the ears, speech-to-text) on the CPU (~6x faster than real time), with
#    live transcription at /v1/audio/transcriptions/realtime for phone calls.

# ---------- settings ----------
SERVER="$HOME/llama.cpp/build/bin/llama-server"
BONSAI_MODEL="${BONSAI_MODEL:-$HOME/models/bonsai/Ternary-Bonsai-2.5-27B-PTQ1_0.gguf}"   # Bonsai 2.5 27B (agentic release)
if [ ! -f "$BONSAI_MODEL" ]; then   # older installs: fall back to any Bonsai 2 file already downloaded
    for f in "$HOME"/models/bonsai/Ternary-Bonsai-2-27B*-PTQ1_0.gguf; do [ -f "$f" ] && BONSAI_MODEL="$f" && break; done
fi
OWL_MODEL="$HOME/models/gui-owl/GUI-Owl-1.5-2B-Instruct.i1-Q4_K_M.gguf"
OWL_MMPROJ="$HOME/models/gui-owl/GUI-Owl-1.5-2B-Instruct.mmproj-Q8_0.gguf"
OWL_PORT=8081
BONSAI_PORT=8082

TTS_SERVER="$HOME/qwentts.cpp/build/tts-server"
# CustomVoice = fixed named speakers (same voice every sentence). The bot asks for TTS_VOICE.
# TTS_VOICE_MODE=clone loads the Base talker, which can clone voices (Phone Studio); the default has built-in voices
if [ "${TTS_VOICE_MODE:-}" = "clone" ]; then
    TTS_MODEL="$HOME/qwentts.cpp/models/qwen-talker-0.6b-base-Q4_K_M.gguf"
else
    TTS_MODEL="$HOME/qwentts.cpp/models/qwen-talker-0.6b-customvoice-Q4_K_M.gguf"
    [ -f "$TTS_MODEL" ] || TTS_MODEL="$HOME/qwentts.cpp/models/qwen-talker-0.6b-base-Q4_K_M.gguf"   # fallback
fi
TTS_CODEC="$HOME/qwentts.cpp/models/qwen-tokenizer-12hz-Q4_K_M.gguf"
TTS_PORT=8083
TTS_CTX=1024             # talker cache size (needs the qt_talker_ctx patch); 1024 = ~80 s of speech per request
TTS_CPU_CORES="0-15"     # if it has to run on the CPU: the performance cores only (i7-14700HX)

EARS_SERVER="$HOME/nemo-speech.cpp/build/cuda-server/bin/nemo-speech"
EARS_MODEL="$HOME/nemo-speech.cpp/models/nemotron-speech-streaming-en-0.6b.q8_0.gguf"
EARS_PORT=8084

BONSAI_CTX=16384         # 16K: room for Hindsight task memory (~35 KB of VRAM per token, ~570 MB total)
BONSAI_NGL=99            # all layers on the GPU; backs off by BACKOFF if it doesn't fit
BACKOFF=4
OWL_NGL=0                # GUI-Owl's brain on the CPU (the GPU goes to Bonsai and the voice)
OWL_VISION_GPU=0         # 1 = also try GUI-Owl's vision on the GPU (uses ~2.4 GB)
OWL_VISION_MIN_FREE=500  # ...and only keep it there if at least this much stays free
LOGDIR="$HOME/.cache/owl-models"
# ------------------------------

mkdir -p "$LOGDIR"

healthy() { curl -s -m 2 "http://127.0.0.1:$1/health" | grep -q '"ok"'; }
answers() { [ "$(curl -s -m 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/")" != "000" ]; }   # any HTTP reply

wait_answers() {   # port, seconds, pid
    for _ in $(seq 1 "$2"); do
        answers "$1" && return 0
        kill -0 "$3" 2>/dev/null || return 1
        sleep 1
    done
    return 1
}

wait_healthy() {   # port, seconds, pid
    for _ in $(seq 1 "$2"); do
        healthy "$1" && return 0
        kill -0 "$3" 2>/dev/null || return 1    # it died (usually out of memory)
        sleep 1
    done
    return 1
}

free_mib() { nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits | head -1 | tr -d ' '; }

show_vram() {
    nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader | sed 's/^/   GPU used, total: /'
    nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader | while IFS=, read -r pid mem; do
        echo "   pid $pid:$mem  ($(ps -p "$pid" -o args= | grep -o -- '--port [0-9]*' || echo '?'))"
    done
}

stop_port() {   # stop whatever model server is on this port (ours or started by hand)
    pkill -f "(llama-server|tts-server|nemo-speech).*--port $1( |\$)" 2>/dev/null && echo "stopped the model on port $1"
    for _ in $(seq 1 15); do answers "$1" || break; sleep 1; done
}

start_tts() {   # $1 = device (CUDA0 or CPU)
    local pre=""
    [ "$1" = "CPU" ] && command -v taskset >/dev/null && pre="taskset -c $TTS_CPU_CORES"
    QWENTTS_CTX="$TTS_CTX" nohup $pre "$TTS_SERVER" --model "$TTS_MODEL" --codec "$TTS_CODEC" \
        --device "$1" --host 127.0.0.1 --port "$TTS_PORT" --lang English > "$LOGDIR/tts.log" 2>&1 &
    local pid=$!
    echo $pid > "$LOGDIR/tts.pid"
    wait_answers "$TTS_PORT" 120 "$pid"
}

out_of_memory() { grep -qiE "out of memory|failed to allocate|cudaMalloc|unable to allocate" "$1"; }

start_owl() {   # $1 = extra flags (e.g. --no-mmproj-offload)
    # fully on the CPU: hide the GPU from it entirely, so it doesn't even hold the ~240 MiB driver setup
    local hide=""
    [ "$1" = "--no-mmproj-offload" ] && hide="CUDA_VISIBLE_DEVICES="
    env $hide nohup "$SERVER" -m "$OWL_MODEL" --mmproj "$OWL_MMPROJ" -ngl "$OWL_NGL" -np 1 --ctx-size 8192 \
        -fa on -ctk q8_0 -ctv q8_0 --host 127.0.0.1 --port "$OWL_PORT" \
        --image-min-tokens 1024 --image-max-tokens 4096 $1 > "$LOGDIR/owl.log" 2>&1 &
    local pid=$!
    echo $pid > "$LOGDIR/owl.pid"
    wait_healthy "$OWL_PORT" 180 "$pid"
}

case "$1" in
    stop)   stop_port "$OWL_PORT"; stop_port "$EARS_PORT"; stop_port "$TTS_PORT"; stop_port "$BONSAI_PORT"; rm -f "$LOGDIR"/*.pid; exit 0 ;;
    status) echo "Bonsai   :$BONSAI_PORT   $(healthy $BONSAI_PORT && echo up || echo down)"
            echo "Voice    :$TTS_PORT   $(answers $TTS_PORT && echo up || echo down)"
            echo "GUI-Owl  :$OWL_PORT   $(healthy $OWL_PORT && echo up || echo down)"
            echo "Ears     :$EARS_PORT   $(answers $EARS_PORT && echo up || echo down)"
            show_vram; exit 0 ;;
esac

[ -x "$SERVER" ]       || { echo "Can't find llama-server at $SERVER"; exit 1; }
[ -f "$BONSAI_MODEL" ] || { echo "Can't find Bonsai at $BONSAI_MODEL"; exit 1; }
[ -f "$OWL_MODEL" ]    || { echo "Can't find GUI-Owl at $OWL_MODEL"; exit 1; }

# ---------- 1. Bonsai (the AI-Staff brain, :8082) — OFF by default ----------
# Disabled so it does NOT auto-start and hog the GPU. The Pinkie VTuber needs the full 8GB for its
# voice on :8085, and Bonsai (~6.4GB) would make it run out of memory on boot.
# Re-enable any time with:  ENABLE_BONSAI=1 ./start_models.sh
if [ "${ENABLE_BONSAI:-1}" != "1" ]; then
    echo "Bonsai (:8082) auto-start is OFF (set ENABLE_BONSAI=1 to turn it back on)."
elif healthy "$BONSAI_PORT"; then
    echo "Bonsai is already running on port $BONSAI_PORT."
else
    # GUI-Owl may be holding GPU memory from the old layout: restart it after Bonsai
    if healthy "$OWL_PORT"; then
        echo "Stopping GUI-Owl so Bonsai can have the GPU first (it restarts right after)..."
        stop_port "$OWL_PORT"
    fi
    answers "$TTS_PORT" && stop_port "$TTS_PORT"
    NGL=$BONSAI_NGL
    for try in 1 2 3 4 5 6; do
        echo "Starting Bonsai with -ngl $NGL (try $try)..."
        nohup "$SERVER" -m "$BONSAI_MODEL" --port "$BONSAI_PORT" \
            -ngl "$NGL" -c "$BONSAI_CTX" -np 1 -fa on -ctk q8_0 -ctv q8_0 \
            > "$LOGDIR/bonsai.log" 2>&1 &
        PID=$!
        echo $PID > "$LOGDIR/bonsai.pid"
        if wait_healthy "$BONSAI_PORT" 240 "$PID"; then
            echo "Bonsai is up ($( [ "$NGL" -ge 64 ] && echo "all layers on the GPU" || echo "$NGL layers on the GPU")). Free VRAM: $(free_mib) MiB"
            break
        fi
        if out_of_memory "$LOGDIR/bonsai.log"; then
            echo "Not enough GPU memory for -ngl $NGL."
            kill "$PID" 2>/dev/null; sleep 2
            [ "$NGL" -gt 64 ] && NGL=64
            NGL=$(( NGL - BACKOFF ))
            [ "$NGL" -lt 0 ] && { echo "Couldn't fit Bonsai at all - see $LOGDIR/bonsai.log"; exit 1; }
        else
            echo "Bonsai didn't start - last lines of $LOGDIR/bonsai.log:"; tail -5 "$LOGDIR/bonsai.log"
            exit 1
        fi
    done
    healthy "$BONSAI_PORT" || { echo "Gave up starting Bonsai - see $LOGDIR/bonsai.log"; exit 1; }
fi

# ---------- 2. the TextNow voice (Qwen3-TTS :8083) — OFF by default ----------
# Disabled so it does NOT auto-start (frees ~1.2 GB of GPU; the Pinkie VTuber runs its own
# voice on :8085). Re-enable any time with:  ENABLE_TEXTNOW_VOICE=1 ./start_models.sh
if [ "${ENABLE_TEXTNOW_VOICE:-1}" != "1" ]; then
    echo "TextNow voice (:8083) auto-start is OFF (set ENABLE_TEXTNOW_VOICE=1 to turn it back on)."
elif [ ! -x "$TTS_SERVER" ] || [ ! -f "$TTS_MODEL" ]; then
    echo "Voice (Qwen3-TTS) not installed at $TTS_SERVER - skipping it."
elif answers "$TTS_PORT"; then
    echo "The voice is already running on port $TTS_PORT."
else
    echo "Starting the voice (Qwen3-TTS) on the GPU..."
    if start_tts CUDA0; then
        echo "Voice is up on the GPU. Free VRAM: $(free_mib) MiB"
    else
        out_of_memory "$LOGDIR/tts.log" && echo "Not enough GPU memory for the voice." || { echo "Voice didn't start on the GPU:"; tail -3 "$LOGDIR/tts.log"; }
        stop_port "$TTS_PORT"
        echo "Starting the voice on the CPU's fast cores instead (slower, about real time)..."
        start_tts CPU && echo "Voice is up on the CPU." || echo "Voice didn't start - see $LOGDIR/tts.log"
    fi
fi
# Cloned voices (Phone Studio) live in voices/; the voice server forgets them on restart, so put them back.
VOICE_DIR="${VOICE_DIR:-$HOME/.local/share/textnow-app/voices}"
if answers "$TTS_PORT" && ls "$VOICE_DIR"/*.wav >/dev/null 2>&1; then
    for w in "$VOICE_DIR"/*.wav; do
        n=$(basename "$w" .wav); t=""; [ -f "${w%.wav}.txt" ] && t=$(cat "${w%.wav}.txt")
        python3 -c 'import base64,json,sys; print(json.dumps({"name":sys.argv[1],"ref_text":sys.argv[2],"wav_b64":base64.b64encode(open(sys.argv[3],"rb").read()).decode()}))' "$n" "$t" "$w" \
            | curl -s -m 120 -X POST -H "Content-Type: application/json" --data-binary @- "http://127.0.0.1:$TTS_PORT/v1/audio/voices" >/dev/null \
            && echo "Cloned voice '$n' loaded."
    done
fi

# ---------- 3. GUI-Owl (the eyes, :8081) — OFF by default ----------
# Disabled so it does NOT auto-start. Re-enable any time with:  ENABLE_GUI_OWL=1 ./start_models.sh
if [ "${ENABLE_GUI_OWL:-0}" != "1" ]; then
    echo "GUI-Owl (:8081) auto-start is OFF (set ENABLE_GUI_OWL=1 to turn it back on)."
elif healthy "$OWL_PORT"; then
    echo "GUI-Owl is already running on port $OWL_PORT."
elif [ "$OWL_VISION_GPU" = "1" ] && start_owl "" && [ "$(free_mib)" -ge "$OWL_VISION_MIN_FREE" ]; then
    echo "GUI-Owl is up (vision on the GPU). Free VRAM: $(free_mib) MiB"
else
    healthy "$OWL_PORT" && stop_port "$OWL_PORT"
    echo "Starting GUI-Owl fully on the CPU..."
    start_owl "--no-mmproj-offload" || { echo "GUI-Owl didn't start - see $LOGDIR/owl.log"; exit 1; }
    echo "GUI-Owl is up (all on the CPU). Free VRAM: $(free_mib) MiB"
fi

# ---------- 4. the ears (Nemotron 3 ASR, :8084) — OFF by default ----------
# Disabled so they do NOT auto-start. Re-enable any time with:  ENABLE_EARS=1 ./start_models.sh
if [ "${ENABLE_EARS:-1}" != "1" ]; then
    echo "Ears (:8084) auto-start is OFF (set ENABLE_EARS=1 to turn them back on)."
elif [ ! -x "$EARS_SERVER" ] || [ ! -f "$EARS_MODEL" ]; then
    echo "Ears (Nemotron ASR) not installed at $EARS_SERVER - skipping them."
elif answers "$EARS_PORT"; then
    echo "The ears are already running on port $EARS_PORT."
else
    echo "Starting the ears (Nemotron 3 ASR) on the CPU..."
    nohup "$EARS_SERVER" serve --asr-model "$EARS_MODEL" --device cpu --host 127.0.0.1 --port "$EARS_PORT" \
        --no-ui > "$LOGDIR/ears.log" 2>&1 &
    EPID=$!
    echo $EPID > "$LOGDIR/ears.pid"
    if wait_answers "$EARS_PORT" 120 "$EPID"; then
        echo "Ears are up (live transcription at :$EARS_PORT/v1/audio/transcriptions/realtime)."
    else
        echo "Ears didn't start - last lines of $LOGDIR/ears.log:"; tail -5 "$LOGDIR/ears.log"
    fi
fi

echo
echo "All running."
show_vram
exit 0
