#!/bin/sh
# 课堂派批阅技能 · Python 环境自检与免安装版获取（macOS / Linux）
#
# 用法：
#   sh ktp_bootstrap.sh                 找到可用 Python 就输出它的路径；没有就下载免安装版后输出路径
#   sh ktp_bootstrap.sh --check         只检测，不下载
#   sh ktp_bootstrap.sh --portable-only 不使用系统 Python，只看 / 只装免安装版
#   sh ktp_bootstrap.sh --help
#
# 输出约定：成功时 stdout 只有一行（Python 解释器的绝对路径），其余说明全部写到 stderr。
# 退出码：0 成功；2 没有可用 Python（已尝试安装但失败，或按 --check 未安装）。
#
# 行为边界：
#   - 只在没有任何可用 Python（3.8 及以上、标准库完整）时才下载；
#   - 只从本文件钉死的地址下载，版本、大小、SHA-256 全部固定，传输失败或校验不过就换下一个地址；
#   - 只解压到用户自己的缓存目录（权限 0700），不改系统设置、不需要管理员、不碰已有 Python；
#   - 不执行下载内容里的任何脚本，只运行校验通过后的解释器做一次自检。
#
# 升级 Python 版本：改下面的 PBS_TAG / PBS_PY，以及 platform_asset 里的校验值和大小。
#
# 维护提醒：变量一律写成 ${var}。macOS 自带的 bash 3.2 在 UTF-8 语言环境下会把紧跟变量名的
# 中文标点并入变量名（变量名后面直接写全角括号就会中招），在 set -u 下直接报错退出。

set -u

PBS_TAG="20261215"
PBS_PY="3.12.16"
# 镜像优先（国内可达、速度快），官方地址兜底；两者校验同一个 SHA-256。
PBS_MIRROR="https://registry.npmmirror.com/-/binary/python-build-standalone/${PBS_TAG}"
PBS_OFFICIAL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}"

USABLE_CODE='import sys, ssl, json, csv, zipfile, hashlib, urllib.request, xml.etree.ElementTree; sys.exit(0 if sys.version_info >= (3, 8) else 1)'

tmp=""
lock=""
lock_owned=0
PYTHON_PATH=""

note() { printf '%s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

usage() {
  cat <<'EOF'
用法：sh ktp_bootstrap.sh [--check] [--portable-only] [--help]

  （无参数）        找到可用 Python 就输出它的路径；没有就下载免安装版后输出路径
  --check           只检测，不下载
  --portable-only   不使用系统 Python，只看 / 只装免安装版
  --help            显示本说明

成功时 stdout 只有一行：Python 解释器的绝对路径。退出码 0 成功，2 没有可用 Python。
EOF
}

default_cache() {
  if [ "$(uname -s)" = "Darwin" ]; then
    printf '%s\n' "${HOME:-}/Library/Caches/ktp-grading"
  elif [ -n "${XDG_CACHE_HOME:-}" ] && [ "${XDG_CACHE_HOME#/}" != "${XDG_CACHE_HOME}" ]; then
    printf '%s\n' "${XDG_CACHE_HOME}/ktp-grading"
  else
    printf '%s\n' "${HOME:-}/.cache/ktp-grading"
  fi
}

# 免安装版 Python 的安装目录：默认在缓存根目录下，可用 KTP_PYTHON_HOME 改到别处。
PY_HOME="${KTP_PYTHON_HOME:-$(default_cache)/python}"
# 输出的解释器路径必须是绝对路径，调用方换目录后还要能用
case "${PY_HOME}" in
  /*) ;;
  *) PY_HOME="$(pwd)/${PY_HOME}" ;;
esac

is_usable() {
  [ -n "${1:-}" ] && [ -x "$1" ] || return 1
  "$1" -I -c "${USABLE_CODE}" </dev/null >/dev/null 2>&1
}

# macOS 上没装命令行工具时，/usr/bin/python3 只是占位命令，一运行就弹安装窗口，不能碰。
is_macos_stub() {
  [ "$(uname -s)" = "Darwin" ] || return 1
  [ "${1:-}" = "/usr/bin/python3" ] || return 1
  xcode-select -p >/dev/null 2>&1 && return 1
  return 0
}

is_musl() {
  if [ -e /lib/ld-musl-x86_64.so.1 ] || [ -e /lib/ld-musl-aarch64.so.1 ]; then
    return 0
  fi
  if have ldd && ldd --version 2>&1 | grep -q '^musl'; then
    return 0
  fi
  return 1
}

# 参数：系统 架构。输出平台键，不支持的平台返回 1。
platform_key_of() {
  case "$1" in
    Darwin)
      case "$2" in
        arm64) printf 'darwin-arm64\n' ;;
        x86_64) printf 'darwin-x86_64\n' ;;
        *) return 1 ;;
      esac ;;
    Linux)
      case "$2" in
        x86_64 | amd64) a=x86_64 ;;
        aarch64 | arm64) a=aarch64 ;;
        *) return 1 ;;
      esac
      if is_musl; then
        printf 'linux-%s-musl\n' "${a}"
      else
        printf 'linux-%s-gnu\n' "${a}"
      fi ;;
    *) return 1 ;;
  esac
}

# 参数：平台键。输出「三元组 SHA256 字节数」。校验值取自该发布的 GitHub 元数据。
platform_asset() {
  case "$1" in
    darwin-arm64) echo "aarch64-apple-darwin 8f49cf65aeaf5f9e412ba809c8fd298bdd062e51995dcbe68fc566d70495ead4 22885300" ;;
    darwin-x86_64) echo "x86_64-apple-darwin b97d29d167d50b9e266b853edfcf8a2ff7923fb063cdf72c7e8f62e4ea9fc2f6 22417057" ;;
    linux-x86_64-gnu) echo "x86_64-unknown-linux-gnu bcf13b51a5db1de95ae4e72498c0d46f14dd79a7fee55b58cb7f4166687b9093 59846364" ;;
    linux-aarch64-gnu) echo "aarch64-unknown-linux-gnu 71bdb4f0109369e12e46517eaf12b0b665164afa7742845e7bca9344ae66e7ae 47456695" ;;
    linux-x86_64-musl) echo "x86_64-unknown-linux-musl a336aa50368c0a4c151775a551ed176e0b84c793908a2e7d99effd24da89a67f 44409499" ;;
    linux-aarch64-musl) echo "aarch64-unknown-linux-musl 7d177d3924a79f5f5c72492d6834991f8a99b793e721761adfb5b189bc38c9ea 44651219" ;;
    *) return 1 ;;
  esac
}

seen=""
add_candidate() {
  case "${seen}" in
    *"
$1
"*) return 0 ;;
  esac
  seen="${seen}
$1
"
  printf '%s\n' "$1"
}

system_candidates() {
  seen=""
  for n in python3 python python3.15 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 python3.8; do
    p=$(command -v "${n}" 2>/dev/null) || continue
    add_candidate "${p}"
  done
  for p in /usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3 \
    "${HOME:-}/.local/bin/python3" /Library/Frameworks/Python.framework/Versions/3.*/bin/python3; do
    [ -x "${p}" ] && add_candidate "${p}"
  done
}

find_system_python() {
  system_candidates | {
    while IFS= read -r p; do
      if is_macos_stub "${p}"; then
        note "跳过 ${p}（macOS 占位命令，未安装命令行工具）"
        continue
      fi
      if is_usable "${p}"; then
        printf '%s\n' "${p}"
        exit 0
      fi
      note "不可用：${p}"
    done
    exit 1
  }
}

portable_python() {
  p="${PY_HOME}/python/bin/python3"
  if is_usable "${p}"; then
    printf '%s\n' "${p}"
    return 0
  fi
  return 1
}

file_size() { wc -c < "$1" | tr -d ' '; }

sha256_of() {
  if have sha256sum; then
    sha256sum "$1" | awk '{print $1}'
  elif have shasum; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif have openssl; then
    openssl dgst -sha256 "$1" | awk '{print $NF}'
  else
    return 1
  fi
}

verify_sha256() {
  got=$(sha256_of "$1") || return 1
  [ "${got}" = "$2" ]
}

# 参数：输出文件、若干下载地址（按顺序尝试）。速度低于 10 KB/s 持续 30 秒就放弃当前来源。
fetch() {
  out=$1
  shift
  if ! have curl && ! have wget; then
    note "没有 curl 或 wget，无法下载"
    return 1
  fi
  for url in "$@"; do
    note "下载 ${url}"
    if have curl; then
      curl -f -s -S -L --connect-timeout 20 --speed-limit 10240 --speed-time 30 \
        --max-time 1500 -o "${out}" "${url}" && return 0
      # 部分网络下 HTTP/2 会中断，再试一次 HTTP/1.1
      curl -f -s -S -L --http1.1 --connect-timeout 20 --speed-limit 10240 --speed-time 30 \
        --max-time 1500 -o "${out}" "${url}" && return 0
    else
      wget -q -T 30 -t 2 -O "${out}" "${url}" && return 0
    fi
    rm -f "${out}"
  done
  return 1
}

# 锁目录里的进程号：进程还在返回 0，已退出返回 1，读不到（锁刚建好还没写，或旧版残留锁）返回 2。
lock_holder_state() {
  holder=""
  if [ -s "${lock}/pid" ]; then
    read -r holder < "${lock}/pid" || :
  fi
  case "${holder}" in
    '' | *[!0-9]*) return 2 ;;
  esac
  if kill -0 "${holder}" 2>/dev/null; then
    return 0
  fi
  return 1
}

# 参数：输出文件、预期大小、预期 SHA-256、若干下载地址（按顺序尝试）。
# 传输失败、大小或校验值不符都换下一个地址；全部失败返回 1。
fetch_verified() {
  out=$1
  want_size=$2
  want_sha=$3
  shift 3
  for url in "$@"; do
    fetch "${out}" "${url}" || continue
    if [ "$(file_size "${out}")" != "${want_size}" ]; then
      note "下载的文件大小与预期不符，已丢弃"
    elif ! verify_sha256 "${out}" "${want_sha}"; then
      note "SHA-256 校验未通过，已丢弃"
    else
      return 0
    fi
    rm -f "${out}"
  done
  return 1
}

# 只清自己拿到的锁：等锁的一方不碰持锁方的锁；锁被抢走后，原持锁方也不碰新持锁方的锁。
cleanup() {
  [ -n "${tmp}" ] && rm -rf "${tmp}"
  if [ "${lock_owned}" = "1" ] && [ "$(cat "${lock}/pid" 2>/dev/null)" = "$$" ]; then
    rm -f "${lock}/pid"
    rmdir "${lock}" 2>/dev/null
  fi
  return 0
}

# 结果放在 PYTHON_PATH，不向 stdout 输出。不要在命令替换里调用本函数：子 shell 不继承 EXIT 陷阱，
# 临时目录和锁会残留。
install_portable() {
  key=$(platform_key_of "$(uname -s)" "$(uname -m)") || {
    note "暂不支持 $(uname -s) $(uname -m) 的自动安装；请自行安装 Python 3.8 以上，或改用浏览器控制台方式。"
    return 1
  }
  asset=$(platform_asset "${key}") || {
    note "没有适用于 ${key} 的免安装包；请自行安装 Python 3.8 以上，或改用浏览器控制台方式。"
    return 1
  }
  # asset 是脚本内固定的三个值（平台 triple、SHA-256、大小），不含空格或通配符，按空格拆分是安全的
  # shellcheck disable=SC2086
  set -- ${asset}
  triple=$1
  want_sha=$2
  want_size=$3
  name="cpython-${PBS_PY}+${PBS_TAG}-${triple}-install_only.tar.gz"

  mkdir -p "${PY_HOME}" || {
    note "无法创建目录 ${PY_HOME}"
    return 1
  }
  if [ ! -w "${PY_HOME}" ]; then
    note "无法写入目录 ${PY_HOME}"
    return 1
  fi
  lock="${PY_HOME}/.lock"
  waited=0
  while :; do
    if mkdir "${lock}" 2>/dev/null; then
      lock_owned=1
      break
    fi
    # 另一个进程正在安装：等它装完直接用
    if portable_python >/dev/null; then
      PYTHON_PATH="${PY_HOME}/python/bin/python3"
      return 0
    fi
    waited=$((waited + 1))
    state=2
    lock_holder_state || state=$?
    if [ "${state}" -eq 0 ]; then
      limit=900
    elif [ "${state}" -eq 1 ]; then
      limit=1
    else
      limit=30
    fi
    if [ "${waited}" -ge "${limit}" ]; then
      if [ "${state}" -eq 1 ]; then
        note "上一个安装进程已退出，接管它的锁"
      else
        note "等待另一个安装进程超时，按残留锁处理"
      fi
      rm -rf "${lock}"
      if mkdir "${lock}" 2>/dev/null; then
        lock_owned=1
        break
      fi
      note "无法取得安装锁"
      return 1
    fi
    sleep 2
  done
  printf '%s\n' "$$" > "${lock}/pid"

  # 等锁期间别的进程可能已经装好
  if portable_python >/dev/null; then
    PYTHON_PATH="${PY_HOME}/python/bin/python3"
    return 0
  fi
  # 进程被杀或断电留下的临时目录：两天没人动过的清掉
  find "${PY_HOME}" -maxdepth 1 -type d -name '.tmp.*' -mtime +1 -exec rm -rf {} + 2>/dev/null || :

  tmp=$(mktemp -d "${PY_HOME}/.tmp.XXXXXX") || {
    note "无法创建临时目录"
    return 1
  }
  note "未找到可用的 Python，正在下载免安装版 Python ${PBS_PY}（约 $((want_size / 1048576)) MB）到 ${PY_HOME}；不改系统设置、不需要管理员密码，删除该目录即可移除。"
  fetch_verified "${tmp}/${name}" "${want_size}" "${want_sha}" "${PBS_MIRROR}/${name}" "${PBS_OFFICIAL}/${name}" || {
    note "下载失败。请检查网络后重试；也可以自行安装 Python 3.8 以上，或改用浏览器控制台方式。"
    return 1
  }
  tar -xzf "${tmp}/${name}" -C "${tmp}" || {
    note "解压失败"
    return 1
  }
  is_usable "${tmp}/python/bin/python3" || {
    note "下载的 Python 无法在这台电脑上运行（系统可能过旧）"
    return 1
  }

  dest="${PY_HOME}/python"
  if [ -e "${dest}" ]; then
    if is_usable "${dest}/bin/python3"; then
      rm -rf "${tmp}"
      PYTHON_PATH="${dest}/bin/python3"
      return 0
    fi
    rm -rf "${dest}"
  fi
  mv "${tmp}/python" "${dest}" || {
    note "安装失败"
    return 1
  }
  rm -rf "${tmp}"
  PYTHON_PATH="${dest}/bin/python3"
}

report() {
  v=$("$1" -I -c 'import sys; print(sys.version.split()[0])' </dev/null 2>/dev/null)
  note "使用 Python ${v:-?}（${2}）：${1}"
  printf '%s\n' "$1"
}

main() {
  mode=install
  portable_only=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --check) mode=check ;;
      --portable-only) portable_only=1 ;;
      -h | --help)
        usage
        return 0
        ;;
      *)
        usage >&2
        return 2
        ;;
    esac
    shift
  done
  if [ -z "${HOME:-}" ] && [ -z "${KTP_PYTHON_HOME:-}" ]; then
    note "无法确定用户目录（HOME 为空）"
    return 2
  fi

  umask 077
  trap cleanup EXIT
  trap 'exit 130' INT TERM HUP

  if [ "${portable_only}" -eq 0 ] && py=$(find_system_python); then
    report "${py}" "系统"
    return 0
  fi
  if py=$(portable_python); then
    report "${py}" "免安装版"
    return 0
  fi
  if [ "${mode}" = check ]; then
    note "未找到可用的 Python（需要 3.8 及以上）"
    return 2
  fi
  install_portable || return 2
  report "${PYTHON_PATH}" "免安装版"
}

# 被测试以库方式加载时（KTP_BOOTSTRAP_LIB=1）只定义函数，不执行。
if [ -z "${KTP_BOOTSTRAP_LIB:-}" ]; then
  main "$@"
  exit $?
fi
