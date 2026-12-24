#Requires -Version 5.1
<#
课堂派批阅技能 · Python 环境自检与免安装版获取（Windows）

用法：
  powershell -NoProfile -ExecutionPolicy Bypass -File ktp_bootstrap.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File ktp_bootstrap.ps1 -Check
  powershell -NoProfile -ExecutionPolicy Bypass -File ktp_bootstrap.ps1 -PortableOnly
  powershell -NoProfile -ExecutionPolicy Bypass -File ktp_bootstrap.ps1 -Help

输出约定：成功时 stdout 只有一行（python.exe 的绝对路径），其余说明全部写到 stderr。
退出码：0 成功；2 没有可用 Python（已尝试安装但失败，或按 -Check 未安装）。

行为边界：
  - 只在没有任何可用 Python（3.8 及以上、标准库完整）时才下载；
  - 只从本文件钉死的地址下载，版本、大小、SHA-256 全部固定，传输失败或校验不过就换下一个地址；
  - 只解压到用户自己的缓存目录，不改系统设置、不需要管理员、不碰已有 Python；
  - 不执行下载内容里的任何脚本，只运行校验通过后的解释器做一次自检。

升级 Python 版本：改下面的 $PyVersion，以及 $Pins 里的校验值和大小。

维护提醒：
  - 本文件必须带 UTF-8 BOM 保存，Windows PowerShell 5.1 靠它正确识别中文。
  - 字符串里的变量一律写成 $($var)。
  - 输出统一走脚本自己创建的 UTF-8 写入器（见 Write-Note / Write-PathLine），
    不依赖控制台代码页，也不依赖 [Console]::OutputEncoding 能否影响已缓存的写入器。
  - 免安装包的标准库在 pythonXY.zip 里，靠旁边的 pythonXY._pth 加入搜索路径。隔离模式（-I）
    不影响它：CPython 的路径计算里，._pth 搜索只会被 Py_SetPath() / Py_SetPythonHome() 覆盖，
    命令行选项不能（见 CPython 源码 Modules/getpath.py），所以 -I 可以照常用。
  - 编写时没有 Windows 环境，本脚本未经真实机器实测，修改时请格外小心。
#>
# 不用 [CmdletBinding()]：普通脚本才会把不认识的参数收进 $args，这样能和 sh 版一样提示用法并以 2 退出。
param(
    [switch]$Check,
    [switch]$PortableOnly,
    [switch]$Help
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# 固定用 UTF-8 输出。否则中文说明在非中文控制台上会变成问号；用户名含中文时，
# 输出的那行路径会按控制台代码页编码，调用方按 UTF-8 解析就会拿到错误路径。
$script:ErrWriter = $null
$script:OutWriter = $null
try {
    $utf8 = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false
    $script:ErrWriter = New-Object -TypeName System.IO.StreamWriter -ArgumentList @([Console]::OpenStandardError(), $utf8)
    $script:ErrWriter.AutoFlush = $true
    $script:OutWriter = New-Object -TypeName System.IO.StreamWriter -ArgumentList @([Console]::OpenStandardOutput(), $utf8)
    $script:OutWriter.AutoFlush = $true
    # 行尾统一用 LF，和 sh 版一致：调用方按 \n 拆分时不会在路径末尾拿到 \r
    $script:ErrWriter.NewLine = "`n"
    $script:OutWriter.NewLine = "`n"
} catch { }

# 这两个函数必须排在所有会用到它们的顶层语句之前：PowerShell 按顺序执行 function 语句，没有定义提升
function Write-Note {
    param([string]$Message)
    if ($script:ErrWriter) { $script:ErrWriter.WriteLine($Message) } else { [Console]::Error.WriteLine($Message) }
}

# 成功时唯一的一行 stdout
function Write-PathLine {
    param([string]$Text)
    if ($script:OutWriter) { $script:OutWriter.WriteLine($Text) } else { [Console]::Out.WriteLine($Text) }
}

$PyVersion = '3.13.17'

if ($env:KTP_PYTHON_HOME) {
    $PyHome = $env:KTP_PYTHON_HOME
} elseif ($env:LOCALAPPDATA) {
    $PyHome = Join-Path $env:LOCALAPPDATA 'ktp-grading\python'
} else {
    $PyHome = ''
}
# 输出的解释器路径必须是绝对路径，调用方换目录后还要能用
try {
    if ($PyHome -and -not [System.IO.Path]::IsPathRooted($PyHome)) {
        $PyHome = Join-Path (Get-Location).Path $PyHome
    }
} catch {
    Write-Note "安装目录无效：$($PyHome)"
    exit 2
}

# 架构 -> @(镜像地址, 官方地址, SHA256, 字节数)。镜像优先，官方地址兜底；两者校验同一个 SHA-256。
# 校验值与大小取自 python.org 实际下载的文件，并与华为镜像的副本比对一致（2026-12-24 核对）。
$Pins = @{
    'amd64' = @(
        "https://mirrors.huaweicloud.com/python/$($PyVersion)/python-$($PyVersion)-embed-amd64.zip",
        "https://www.python.org/ftp/python/$($PyVersion)/python-$($PyVersion)-embed-amd64.zip",
        '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38',
        11441267
    )
    'arm64' = @(
        "https://mirrors.huaweicloud.com/python/$($PyVersion)/python-$($PyVersion)-embed-arm64.zip",
        "https://www.python.org/ftp/python/$($PyVersion)/python-$($PyVersion)-embed-arm64.zip",
        '7b58787a047b400edbfcb539aa3cdb4e2ed77bf0f22cae42b7c01cedd7dd6614',
        10813980
    )
}

$UsableCode = 'import sys, ssl, json, csv, zipfile, hashlib, urllib.request, xml.etree.ElementTree; sys.exit(0 if sys.version_info >= (3, 8) else 1)'
$script:PythonPath = ''

function Show-Usage {
    param([switch]$ToError)
    $text = @'
用法：powershell -NoProfile -ExecutionPolicy Bypass -File ktp_bootstrap.ps1 [-Check] [-PortableOnly] [-Help]

  （无参数）      找到可用 Python 就输出它的路径；没有就下载免安装版后输出路径
  -Check          只检测，不下载
  -PortableOnly   不使用系统 Python，只看 / 只装免安装版
  -Help           显示本说明

成功时 stdout 只有一行：python.exe 的绝对路径。退出码 0 成功，2 没有可用 Python。
'@
    if ($ToError) { Write-Note $text } else { Write-PathLine $text }
}

function Test-Usable {
    param([string]$Path)
    $ErrorActionPreference = 'Continue'
    if ([string]::IsNullOrEmpty($Path)) { return $false }
    try {
        if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
        # 先清空：进程没能启动时 $LASTEXITCODE 可能还留着上一次成功调用的 0
        $global:LASTEXITCODE = $null
        '' | & $Path -I -c $UsableCode *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Get-PortablePath {
    return (Join-Path $PyHome 'python\python.exe')
}

function Get-SystemCandidates {
    $list = New-Object System.Collections.Generic.List[string]

    # PATH 上的 python：排除 Microsoft Store 目录里的 python.exe——没装 Python 时运行它会弹出商店
    # （真正从商店安装的 Python 也在这里，同样跳过）。
    foreach ($name in @('python.exe', 'python3.exe')) {
        $cmds = @(Get-Command $name -All -ErrorAction SilentlyContinue)
        foreach ($cmd in $cmds) {
            $src = $null
            try { $src = $cmd.Source } catch { }
            if (-not $src) { continue }
            $dir = [System.IO.Path]::GetDirectoryName($src)
            if ($dir -and $dir.TrimEnd('\').EndsWith('\Microsoft\WindowsApps', [System.StringComparison]::OrdinalIgnoreCase)) {
                Write-Note "跳过 $($src)（Microsoft Store 目录）"
                continue
            }
            $list.Add($src)
        }
    }

    # python.org 安装包写进注册表的位置（含 32 位 Python 在 64 位系统上的位置）。
    foreach ($root in @('HKCU:\Software\Python\PythonCore', 'HKLM:\SOFTWARE\Python\PythonCore', 'HKLM:\SOFTWARE\WOW6432Node\Python\PythonCore')) {
        $keys = @(Get-ChildItem -Path $root -ErrorAction SilentlyContinue)
        foreach ($key in $keys) {
            $props = Get-ItemProperty -Path (Join-Path $key.PSPath 'InstallPath') -ErrorAction SilentlyContinue
            if (-not $props) { continue }
            $val = $props.'(default)'
            if (-not $val) { continue }
            $exe = Join-Path $val 'python.exe'
            if (Test-Path -LiteralPath $exe -PathType Leaf) { $list.Add($exe) }
        }
    }

    # 常见安装位置（PATH 里没有时）。
    $globs = @()
    if ($env:LOCALAPPDATA) { $globs += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe') }
    $globs += @('C:\Python3*\python.exe', 'C:\Program Files\Python3*\python.exe', 'C:\Program Files (x86)\Python3*\python.exe')
    foreach ($g in $globs) {
        $items = @(Get-Item -Path $g -ErrorAction SilentlyContinue)
        foreach ($item in $items) {
            if ($item -and $item.FullName) { $list.Add($item.FullName) }
        }
    }

    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $out = New-Object System.Collections.Generic.List[string]
    foreach ($p in $list) {
        if ($seen.Add($p)) { $out.Add($p) }
    }
    return $out.ToArray()
}

function Get-Arch {
    $a = $env:PROCESSOR_ARCHITEW6432
    if (-not $a) { $a = $env:PROCESSOR_ARCHITECTURE }
    switch ($a) {
        'AMD64' { return 'amd64' }
        'ARM64' { return 'arm64' }
        default { return $null }
    }
}

function Get-Sha256 {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

# curl.exe 不读 Windows 的系统代理设置（只认环境变量）。系统代理开着、又没有环境变量代理时，
# curl 会一直连不上，这时直接用 Invoke-WebRequest（它读系统代理）。
function Test-SystemProxy {
    if ($env:https_proxy -or $env:http_proxy -or $env:HTTPS_PROXY -or $env:HTTP_PROXY) { return $false }
    try {
        $k = Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction Stop
    } catch {
        return $false
    }
    if ($k.ProxyEnable -eq 1 -and $k.ProxyServer) { return $true }
    if ($k.AutoConfigURL) { return $true }
    return $false
}

# 下载一个地址到 $OutFile。成功返回 $true。
function Invoke-Fetch {
    param([string]$Url, [string]$OutFile, [bool]$PreferIwr)
    $curl = $null
    if (-not $PreferIwr) {
        try { $curl = Get-Command 'curl.exe' -ErrorAction SilentlyContinue } catch { }
    }
    if ($curl) {
        # Windows 10 1803 起自带 curl.exe：用它可以像 sh 版一样，在速度低于 10 KB/s 持续 30 秒时放弃当前来源
        $ErrorActionPreference = 'Continue'
        try {
            $global:LASTEXITCODE = $null
            & $curl.Source -f -s -S -L --connect-timeout 20 --speed-limit 10240 --speed-time 30 --max-time 1500 -o $OutFile $Url *> $null
            if ($LASTEXITCODE -eq 0) { return $true }
            # 28 = 超时或速度过低：换下一个来源，不要用没有速度下限的 Invoke-WebRequest 重试同一地址
            if ($LASTEXITCODE -eq 28) { return $false }
        } catch { }
    }
    # 兜底：Invoke-WebRequest 能读 Windows 的代理设置。必须 -ErrorAction Stop，否则非终止错误进不了 catch
    try {
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing -TimeoutSec 900 -ErrorAction Stop
        return $true
    } catch {
        Write-Note "失败：$($_.Exception.Message)"
        return $false
    }
}

# 参数：输出文件、下载地址（按顺序尝试）、预期大小、预期 SHA-256。
# 传输失败、大小或校验值不符都换下一个地址；全部失败返回 $false。
function Invoke-Download {
    param([string]$OutFile, [string[]]$Urls, [long]$WantSize, [string]$WantSha)
    try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }
    $preferIwr = Test-SystemProxy
    foreach ($url in $Urls) {
        Write-Note "下载 $($url)"
        if (Invoke-Fetch $url $OutFile $preferIwr) {
            if ((Get-Item -LiteralPath $OutFile).Length -eq $WantSize) {
                if ((Get-Sha256 $OutFile) -eq $WantSha) { return $true }
                Write-Note 'SHA-256 校验未通过，已丢弃'
            } else {
                Write-Note '下载的文件大小与预期不符，已丢弃'
            }
        }
        if (Test-Path -LiteralPath $OutFile) {
            Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue
        }
    }
    return $false
}

# 锁目录里的进程号：进程还在返回 0，已退出返回 1，读不到（锁刚建好还没写，或旧版残留锁）返回 2。
function Get-LockHolderState {
    param([string]$Lock)
    $pidText = ''
    try {
        $pidText = ([string](@(Get-Content -LiteralPath (Join-Path $Lock 'pid') -ErrorAction SilentlyContinue)[0])).Trim()
    } catch { }
    $n = 0
    if (-not [int]::TryParse($pidText, [ref]$n)) { return 2 }
    # 先看进程表里有没有这个进程号（不依赖能不能打开它）；连进程表都读不到时，当作还在
    $procs = $null
    try { $procs = [System.Diagnostics.Process]::GetProcesses() } catch { return 0 }
    $found = $false
    foreach ($p in $procs) {
        if ($p.Id -eq $n) { $found = $true }
        $p.Dispose()
    }
    if (-not $found) { return 1 }
    # 读得到进程名、又不是 PowerShell：进程号被别的程序复用了，不算持锁方还在
    $name = ''
    try { $name = [string]([System.Diagnostics.Process]::GetProcessById($n)).ProcessName } catch { }
    if ($name -and $name -notlike 'powershell*' -and $name -ne 'pwsh') { return 1 }
    return 0
}

# 结果放在 $script:PythonPath，不向 stdout 输出。
function Install-Portable {
    $arch = Get-Arch
    if (-not $arch -or -not $Pins.ContainsKey($arch)) {
        Write-Note '暂不支持这个系统架构的自动安装；请自行安装 Python 3.8 以上，或改用浏览器控制台方式。'
        return $false
    }
    $pin = $Pins[$arch]
    $urls = @($pin[0], $pin[1])
    $wantSha = $pin[2]
    $wantSize = $pin[3]

    try {
        if (-not (Test-Path -LiteralPath $PyHome -PathType Container)) {
            New-Item -ItemType Directory -LiteralPath $PyHome -Force | Out-Null
        }
    } catch {
        Write-Note "无法创建目录 $($PyHome)"
        return $false
    }
    # 目录已存在但不可写时，后面取锁会一直失败，先单独试一次写入
    $probe = Join-Path $PyHome ('.probe.' + [Guid]::NewGuid().ToString('N').Substring(0, 6))
    try {
        Set-Content -LiteralPath $probe -Value 'x' -Encoding ASCII -ErrorAction Stop
        Remove-Item -LiteralPath $probe -Force -ErrorAction SilentlyContinue
    } catch {
        Write-Note "无法写入目录 $($PyHome)"
        return $false
    }

    # 目录锁：New-Item 在目录已存在时会报错，借此判断是否有另一个进程在安装。锁里写持锁进程的 PID，
    # 等锁的一方靠它区分「还在安装」和「进程已退出」。
    $lock = Join-Path $PyHome '.lock'
    $lockOwned = $false
    $waited = 0
    while ($true) {
        if (Test-Usable (Get-PortablePath)) {
            $script:PythonPath = Get-PortablePath
            return $true
        }
        $gotLock = $false
        try {
            New-Item -ItemType Directory -LiteralPath $lock -ErrorAction Stop | Out-Null
            $gotLock = $true
        } catch { }
        if ($gotLock) { $lockOwned = $true; break }
        $waited++
        $state = Get-LockHolderState $lock
        $limit = 30
        if ($state -eq 0) { $limit = 900 } elseif ($state -eq 1) { $limit = 1 }
        if ($waited -ge $limit) {
            if ($state -eq 1) {
                Write-Note '上一个安装进程已退出，接管它的锁'
            } else {
                Write-Note '等待另一个安装进程超时，按残留锁处理'
            }
            Remove-Item -LiteralPath $lock -Recurse -Force -ErrorAction SilentlyContinue
            try {
                New-Item -ItemType Directory -LiteralPath $lock -ErrorAction Stop | Out-Null
                $lockOwned = $true
            } catch {
                Write-Note '无法取得安装锁'
                return $false
            }
            break
        }
        Start-Sleep -Seconds 2
    }

    # 从这里开始的一切都受 finally 保护：失败或中断时清掉临时目录和锁。
    $tmp = ''
    try {
        Set-Content -LiteralPath (Join-Path $lock 'pid') -Value $PID -Encoding ASCII
        # 等锁期间别的进程可能已经装好
        if (Test-Usable (Get-PortablePath)) {
            $script:PythonPath = Get-PortablePath
            return $true
        }
        # 进程被杀或断电留下的临时目录和试写文件：两天没人动过的清掉
        $old = @(Get-ChildItem -LiteralPath $PyHome -Directory -Filter '.tmp.*' -ErrorAction SilentlyContinue |
            Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-2) })
        $old += @(Get-ChildItem -LiteralPath $PyHome -File -Filter '.probe.*' -ErrorAction SilentlyContinue |
            Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-2) })
        foreach ($d in $old) {
            Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }

        $tmp = Join-Path $PyHome ('.tmp.' + [Guid]::NewGuid().ToString('N').Substring(0, 6))
        New-Item -ItemType Directory -LiteralPath $tmp -Force | Out-Null
        $mb = [math]::Round($wantSize / 1MB)
        Write-Note "未找到可用的 Python，正在下载免安装版 Python $($PyVersion)（约 $($mb) MB）到 $($PyHome)；不改系统设置、不需要管理员密码，删除该目录即可移除。"
        $zip = Join-Path $tmp 'python.zip'
        if (-not (Invoke-Download $zip $urls $wantSize $wantSha)) {
            Write-Note '下载失败。请检查网络后重试；也可以自行安装 Python 3.8 以上，或改用浏览器控制台方式。'
            return $false
        }
        try {
            Expand-Archive -LiteralPath $zip -DestinationPath $tmp -Force -ErrorAction Stop
        } catch {
            Write-Note '解压失败'
            return $false
        }
        Remove-Item -LiteralPath $zip -Force
        if (-not (Test-Usable (Join-Path $tmp 'python.exe'))) {
            Write-Note '下载的 Python 无法在这台电脑上运行（系统可能过旧）'
            return $false
        }

        $dest = Join-Path $PyHome 'python'
        if (Test-Path -LiteralPath $dest) {
            if (Test-Usable (Join-Path $dest 'python.exe')) {
                $script:PythonPath = Join-Path $dest 'python.exe'
                return $true
            }
            try {
                Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction Stop
            } catch {
                Write-Note '安装失败'
                return $false
            }
        }
        try {
            Move-Item -LiteralPath $tmp -Destination $dest -ErrorAction Stop
        } catch {
            Write-Note '安装失败'
            return $false
        }
        $script:PythonPath = Join-Path $dest 'python.exe'
        return $true
    } finally {
        if ($tmp -and (Test-Path -LiteralPath $tmp)) {
            Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
        # 只清自己拿到的锁：锁被别的进程接管后，不碰它
        if ($lockOwned) {
            $mine = $false
            try {
                $mine = ([string](@(Get-Content -LiteralPath (Join-Path $lock 'pid') -ErrorAction SilentlyContinue)[0])).Trim() -eq [string]$PID
            } catch { }
            if ($mine) {
                Remove-Item -LiteralPath $lock -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

function Show-Report {
    param([string]$Path, [string]$Kind)
    $ver = '?'
    $ErrorActionPreference = 'Continue'
    try {
        $v = & $Path -I -c 'import sys; print(sys.version.split()[0])' 2>$null | Select-Object -First 1
        if ($v) { $ver = [string]$v }
    } catch { }
    Write-Note "使用 Python $($ver)（$($Kind)）：$($Path)"
    Write-PathLine $Path
}

try {
    # 也接受 sh 版的 --check / --portable-only / --help 写法
    $unknown = @()
    foreach ($a in @($args)) {
        switch ($a) {
            '--check' { $Check = $true }
            '--portable-only' { $PortableOnly = $true }
            '--help' { $Help = $true }
            default { $unknown += $a }
        }
    }
    if ($unknown.Count -gt 0) {
        Write-Note "不认识的参数：$($unknown -join ' ')"
        Show-Usage -ToError
        exit 2
    }
    if ($Help) {
        Show-Usage
        exit 0
    }
    if (-not $PyHome) {
        Write-Note '无法确定用户目录（LOCALAPPDATA 为空）'
        exit 2
    }

    $py = ''
    if (-not $PortableOnly) {
        foreach ($cand in @(Get-SystemCandidates)) {
            if (Test-Usable $cand) {
                $py = $cand
                break
            }
            Write-Note "不可用：$($cand)"
        }
    }
    $portable = Get-PortablePath
    if (-not $py -and (Test-Usable $portable)) {
        $py = $portable
    }
    if (-not $py) {
        if ($Check) {
            Write-Note '未找到可用的 Python（需要 3.8 及以上）'
            exit 2
        }
        $ok = @(Install-Portable)[-1]
        if (-not $ok) { exit 2 }
        $py = $script:PythonPath
    }

    $kind = '系统'
    if ($py -eq $portable) { $kind = '免安装版' }
    Show-Report $py $kind
    exit 0
} catch {
    Write-Note "引导脚本出错：$($_.Exception.Message)"
    exit 2
}
