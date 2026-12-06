#!/bin/sh
# Build the FFprobe that ships with the uploader: build_ffprobe.sh FFMPEG_TARBALL linux|windows OUTDIR
#
# It reads MP3 and M4B and nothing else. There is no --enable-gpl, so the binary is LGPL 2.1 or
# later, and its corresponding source is the FFmpeg tarball plus this script. The Windows build
# cross-compiles with mingw-w64 (Debian/Ubuntu package mingw-w64). Both builds link statically.
set -eu

tarball=$(realpath "$1")
target=$2
out=$(realpath -m "$3")

case $target in
	linux) cross="" exe=ffprobe ;;
	windows) cross="--enable-cross-compile --target-os=mingw32 --arch=x86_64 --cross-prefix=x86_64-w64-mingw32-" exe=ffprobe.exe ;;
	*) echo "target must be linux or windows" >&2; exit 2 ;;
esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
tar -xJf "$tarball" -C "$work" --strip-components=1
cd "$work"

# shellcheck disable=SC2086 # $cross is a list of flags
./configure $cross \
	--disable-everything --disable-autodetect --disable-programs --enable-ffprobe \
	--disable-avdevice --disable-avfilter --disable-swscale --disable-swresample \
	--disable-doc --disable-network --disable-debug --disable-x86asm \
	--enable-protocol=file --enable-demuxer=mov,mp3 --enable-parser=aac,mpegaudio \
	--enable-decoder=aac,alac,mp3,mp3float \
	--extra-ldflags=-static
make -j"$(nproc)" "$exe"
mkdir -p "$out"
cp "$exe" "$out/$exe"
