#!/bin/sh
# Run, inside the built image, the tests that start the optional readers' real programs: Tesseract for picture
# subtitles, FFmpeg for closed captions, and the speech program with its models. Nothing else can prove these: the
# programs exist only in the image.
#
#     docker run --rm -u 0:0 -e CI=true -e PLEXIAC_SPEECH_SAMPLE=/speech/jfk.wav \
#         -v "$PWD:/repo:ro" -v <folder with the recording>:/speech:ro --entrypoint sh <image> /repo/scripts/ci_real_readers.sh
#
# The image ships no package installer, so the test runner is installed into this throwaway container only. A test that
# is skipped here fails the run: a real-program test that did not run proves nothing.
set -eu
python -m ensurepip >/dev/null
python -m pip install --quiet --no-cache-dir --root-user-action=ignore pytest==9.2.0 pytest-asyncio==1.5.0
cd /repo
if [ -n "${PLEXIAC_SPEECH_SAMPLE:-}" ]; then
    # for the log: what the speech program itself says about the recording, before any test judges it (the recording
    # goes into a Matroska file first: the app's guard refuses a bare audio file)
    probe=$(mktemp -d)
    ffmpeg -nostdin -loglevel error -i "$PLEXIAC_SPEECH_SAMPLE" -c:a aac -b:a 96k "$probe/speech.mkv"
    python scripts/speech_probe.py "$probe/speech.mkv" || true
fi
out=$(mktemp)
status=0
python -m pytest -q -p no:cacheprovider -rs -k real \
    tests/test_subtitles_ocr.py tests/test_subtitles_pgs_real.py tests/test_subtitles_captions.py \
    tests/test_subtitles_speech.py >"$out" 2>&1 || status=$?
cat "$out"
if grep -q "^SKIPPED" "$out"; then
    echo "a real-program test was skipped inside the image" >&2
    exit 1
fi
exit "$status"
