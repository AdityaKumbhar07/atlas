# Project Atlas — Production C++20 Scanners & Agent (`core_cpp/`)

> Note: `core_cpp/common/httplib.h` is pinned to `cpp-httplib` `v0.18.3` because newer releases dropped Windows 7 (`_WIN32_WINNT=0x0601`) support.

## Exact Build Commands

### MSYS2 MINGW64 (`atlas_win7.exe` — Win7 SP1 x64 static binary)
```bash
cd /d/work/atlas/core_cpp/win7_agent
g++ -std=c++20 -O2 -static -static-libgcc -static-libstdc++ -D_WIN32_WINNT=0x0601 -I../common main.cpp -lz -lws2_32 -liphlpapi -o ../../bin/atlas_win7.exe
```

### MSYS2 UCRT64 (`atlas_win11.exe` — Win11 multi-threaded NVMe scanner)
```bash
cd /d/work/atlas/core_cpp/win11_scanner
g++ -std=c++20 -O2 -static -I../common main.cpp -lz -o ../../bin/atlas_win11.exe
```

### Android NDK (`atlas_android` — ARM64 static binary)
```bash
cd /d/work/atlas/core_cpp/android_scanner
aarch64-linux-android28-clang++ -std=c++20 -O2 -static-libstdc++ -I../common main.cpp -lz -o ../../bin/atlas_android
```
