<#
.SYNOPSIS
    AionsHome 测试入口：定向测试、快速 CI、扩展慢测、浏览器测试与断点续跑。
.DESCRIPTION
    -Profile fast：清单内的主站 unittest、pytest、JS、会客室单测和 Android JVM。
    -Profile slow：主站剩余 Python/JS、会客室剩余 Python（不含 Playwright）。
    -Profile browser：单独运行主站 Playwright 测试，含未以 _browser 命名的文件。
    真设备回归不由本脚本启动；按 aion-chat/docs/devices.md 准备 Android 并在真机操作。
    不传 Profile 时保留主站的 -Suite / -Name / -Filter 定向调用。
    默认启用单用例超时与套件超时，超时或异常退出一律计入失败并清理子进程树。
    大批量运行可搭配 -ChunkSize、-CheckpointDir、-Resume 实现分片隔离、增量落盘与断点续跑。
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Profile fast
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Name test_reply_timing
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run-tests.ps1 -Suite python -ChunkSize 18 -CheckpointDir D:\Temp\run-ckpt -Resume
#>
param(
    [ValidateSet('fast', 'slow', 'browser')][string]$Profile,
    [ValidateSet('python', 'pytest', 'js', 'all')][string]$Suite = 'python',
    [string]$Name = '',
    [string]$Filter = 'test_*',
    # 可指定 CI 已配置的会客室专用环境，不回退到主站环境。
    [string]$LoungePython,
    [int]$TestTimeoutSeconds = 120,
    [int]$SuiteTimeoutSeconds = 600,
    [int]$ChunkSize = 0,
    [string]$CheckpointDir = '',
    [switch]$Resume,
    [switch]$PreflightOnly,
    [switch]$FailFast,
    [switch]$Quiet,
    [switch]$VerboseOutput
)

$ErrorActionPreference = 'Stop'
$total = [Diagnostics.Stopwatch]::StartNew()
$startedAt = [DateTimeOffset]::Now.ToString('o')
$invokedCommand = (@('run-tests.ps1') + @($PSBoundParameters.GetEnumerator() | ForEach-Object {
    if ($_.Value -is [switch]) { if ($_.Value.IsPresent) { "-$($_.Key)" } }
    else { "-$($_.Key) $($_.Value)" }
})) -join ' '
if ($Profile -and ($PSBoundParameters.ContainsKey('Suite') -or
        $PSBoundParameters.ContainsKey('Name') -or $PSBoundParameters.ContainsKey('Filter'))) {
    throw '-Profile 不能和 -Suite、-Name、-Filter 一起使用。'
}
if ($Name -and $Name -notmatch '^test_[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*$') {
    throw '-Name 必须是 test_ 开头的 unittest 模块名，也可以附带类和方法名。'
}
if ($TestTimeoutSeconds -lt 1) { throw '-TestTimeoutSeconds 必须大于等于 1。' }
if ($SuiteTimeoutSeconds -lt 1) { throw '-SuiteTimeoutSeconds 必须大于等于 1。' }
if ($ChunkSize -lt 0) { throw '-ChunkSize 不能为负数。' }
if ($Resume -and -not $CheckpointDir) { throw '-Resume 必须配合 -CheckpointDir 使用。' }

$showFullOutput = $VerboseOutput -and -not $Quiet
$workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$serverDir = Join-Path $workspace 'aion-chat'
$python = Join-Path $workspace '.venv\Scripts\python.exe'
$loungeDir = Join-Path $workspace 'AionsHome-Visitor-Lounge'
$loungeTestDir = Join-Path $loungeDir 'tests'
if ($LoungePython) {
    $LoungePython = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LoungePython)
} else {
    $LoungePython = Join-Path $loungeDir '.venv\Scripts\python.exe'
}
$androidDir = Join-Path $workspace 'AionApp'
$pythonRunner = Join-Path $PSScriptRoot 'test-runner-python.py'
$nodeReporter = [Uri]::new((Join-Path $PSScriptRoot 'test-runner-node.cjs')).AbsoluteUri

function Get-TestNames([string]$Root, [string]$Pattern) {
    if (Test-Path -LiteralPath $Root -PathType Container) {
        Get-ChildItem -LiteralPath $Root -Filter $Pattern -File | Sort-Object Name |
            Select-Object -ExpandProperty Name
    }
}

function Test-IsBrowserFile([string]$Name) {
    $path = Join-Path $serverDir $Name
    return $Name -like '*_browser.js' -or ((Test-Path -LiteralPath $path -PathType Leaf) -and
        (Select-String -LiteralPath $path -Pattern '\bplaywright\b|PLAYWRIGHT_PATH' -Quiet))
}

$rawPlan = [Collections.Generic.List[object]]::new()
function Add-TestSuite([string]$Label, [string]$Mode, [string]$Root, [string[]]$Targets,
        [switch]$AllowEmpty, [switch]$Browser, [switch]$RequireEachTarget) {
    $rawPlan.Add([pscustomobject]@{
        Label = $Label; Mode = $Mode; Root = $Root; Targets = @($Targets | Where-Object { $_ })
        AllowEmpty = [bool]$AllowEmpty; Browser = [bool]$Browser
        RequireEachTarget = [bool]$RequireEachTarget
    })
}

if ($Profile) {
    $groups = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'test-profiles.json') -Raw -Encoding UTF8 |
        ConvertFrom-Json
    if ($Profile -eq 'fast') {
        $overlap = @($groups.mainJs | Where-Object { Test-IsBrowserFile $_ })
        if ($overlap.Count) { throw "fast 清单包含浏览器测试：$($overlap -join ', ')" }
        Add-TestSuite '主站 / unittest' 'unittest' $serverDir $groups.mainUnittest -RequireEachTarget
        Add-TestSuite '主站 / pytest' 'pytest' $serverDir $groups.mainPytest -RequireEachTarget
        Add-TestSuite '主站 / node:test' 'node' $serverDir $groups.mainJs -RequireEachTarget
        Add-TestSuite '会客室 / pytest' 'lounge' $loungeTestDir $groups.loungePytest -RequireEachTarget
        Add-TestSuite 'Android / JVM JUnit' 'android' $androidDir @()
    } elseif ($Profile -eq 'slow') {
        $allPy = @(Get-TestNames $serverDir 'test_*.py')
        $allJs = @(Get-TestNames $serverDir 'test_*.js')
        $loungePy = @(Get-TestNames $loungeTestDir 'test_*.py')
        Add-TestSuite '主站扩展 / unittest' 'unittest' $serverDir @($allPy | Where-Object { $_ -notin $groups.mainUnittest })
        Add-TestSuite '主站扩展 / pytest' 'pytest' $serverDir @($allPy | Where-Object { $_ -notin $groups.mainPytest })
        # 存量 slow/browser 含 32 个顶层裸 assert JS 脚本（不发 node:test 文件级 summary），迁完前暂不强制逐文件 summary；fast 与定向 -Suite js 保持零容忍。
        Add-TestSuite '主站扩展 / node:test' 'node' $serverDir @($allJs | Where-Object { $_ -notin $groups.mainJs -and -not (Test-IsBrowserFile $_) })
        Add-TestSuite '会客室扩展 / pytest' 'lounge' $loungeTestDir @($loungePy | Where-Object { $_ -notin $groups.loungePytest }) -RequireEachTarget
    } else {
        $browserTests = @(Get-TestNames $serverDir 'test_*.js' | Where-Object { Test-IsBrowserFile $_ })
        Add-TestSuite '主站 / Playwright' 'node' $serverDir $browserTests -Browser
    }
} else {
    $py = @(Get-TestNames $serverDir "$Filter.py")
    # -Suite all 定向运行时可以只匹配一种框架；全都没跑仍失败。
    $allowEmpty = $Suite -eq 'all' -and $Filter -ne 'test_*'
    if ($Suite -in @('python', 'all')) {
        $targets = if ($Name) { @($Name) } else { $py }
        Add-TestSuite '主站 / unittest' 'unittest' $serverDir $targets -AllowEmpty:$allowEmpty -RequireEachTarget:($Suite -eq 'python')
    }
    if ($Suite -in @('pytest', 'all')) {
        Add-TestSuite '主站 / pytest' 'pytest' $serverDir $py -AllowEmpty:$allowEmpty -RequireEachTarget:($Suite -eq 'pytest')
    }
    if ($Suite -in @('js', 'all')) {
        Add-TestSuite '主站 / node:test' 'node' $serverDir @(Get-TestNames $serverDir "$Filter.js") -AllowEmpty:$allowEmpty -RequireEachTarget
    }
}

$defaultAutoChunkThreshold = 15
$defaultAutoChunkSize = 12
$explicitChunkSize = $PSBoundParameters.ContainsKey('ChunkSize')

$plan = [Collections.Generic.List[object]]::new()
for ($s = 0; $s -lt $rawPlan.Count; $s++) {
    $item = $rawPlan[$s]
    $effectiveChunk = if ($explicitChunkSize) {
        $ChunkSize
    } elseif ($item.Mode -ne 'android' -and $item.Targets.Count -gt $defaultAutoChunkThreshold) {
        $defaultAutoChunkSize
    } else { 0 }
    if ($effectiveChunk -gt 0 -and $item.Mode -ne 'android' -and $item.Targets.Count -gt $effectiveChunk) {
        $totalChunks = [int][Math]::Ceiling($item.Targets.Count / [double]$effectiveChunk)
        for ($c = 0; $c -lt $totalChunks; $c++) {
            $start = $c * $effectiveChunk
            $end = [Math]::Min($start + $effectiveChunk - 1, $item.Targets.Count - 1)
            $slice = @($item.Targets[$start..$end])
            $plan.Add([pscustomobject]@{
                UnitId = ('suite-{0:00}-chunk-{1:00}' -f $s, $c)
                Label = ('{0} [{1}/{2}]' -f $item.Label, ($c + 1), $totalChunks)
                Mode = $item.Mode; Root = $item.Root; Targets = $slice
                AllowEmpty = $item.AllowEmpty; Browser = $item.Browser
                RequireEachTarget = $item.RequireEachTarget
            })
        }
    } else {
        $plan.Add([pscustomobject]@{
            UnitId = ('suite-{0:00}' -f $s)
            Label = $item.Label; Mode = $item.Mode; Root = $item.Root; Targets = $item.Targets
            AllowEmpty = $item.AllowEmpty; Browser = $item.Browser
            RequireEachTarget = $item.RequireEachTarget
        })
    }
}

function Format-WinArg([string]$Arg) {
    if ($null -eq $Arg -or $Arg -eq '') { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $sb = [Text.StringBuilder]::new('"')
    $slashes = 0
    foreach ($ch in $Arg.ToCharArray()) {
        if ($ch -eq '\') {
            $slashes++
        } elseif ($ch -eq '"') {
            if ($slashes -gt 0) { $null = $sb.Append('\', $slashes * 2); $slashes = 0 }
            $null = $sb.Append('\"')
        } else {
            if ($slashes -gt 0) { $null = $sb.Append('\', $slashes); $slashes = 0 }
            $null = $sb.Append($ch)
        }
    }
    if ($slashes -gt 0) { $null = $sb.Append('\', $slashes * 2) }
    $null = $sb.Append('"')
    return $sb.ToString()
}

function Stop-ProcessTree([int]$ProcessId) {
    try {
        $psi = [Diagnostics.ProcessStartInfo]::new('taskkill.exe', "/PID $ProcessId /T /F")
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $killer = [Diagnostics.Process]::Start($psi)
        if ($killer) {
            $null = $killer.WaitForExit(5000)
            $killer.Dispose()
        }
    } catch { }
}

function Write-AtomicText([string]$Path, [string]$Text) {
    $tmp = "$Path.tmp"
    [IO.File]::WriteAllText($tmp, $Text, [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $tmp -Destination $Path -Force
}

function Read-ProcessText([string]$Path) {
    $bytes = [IO.File]::ReadAllBytes($Path)
    if ($bytes.Length -eq 0) { return '' }
    if ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
        return [Text.Encoding]::Unicode.GetString($bytes, 2, $bytes.Length - 2)
    }
    if ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF) {
        return [Text.Encoding]::BigEndianUnicode.GetString($bytes, 2, $bytes.Length - 2)
    }
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        return [Text.UTF8Encoding]::new($false).GetString($bytes, 3, $bytes.Length - 3)
    }
    return [Text.UTF8Encoding]::new($false).GetString($bytes)
}

function Invoke-Native([string]$Exe, [string[]]$Arguments, [int]$TimeoutSeconds,
        [string]$LogPath = '', [switch]$TailOnly) {
    if ($showFullOutput) { Write-Host ("  {0} {1}" -f $Exe, ($Arguments -join ' ')) -ForegroundColor DarkGray }
    $outFile = Join-Path $runDir ("out-{0}.tmp" -f [Guid]::NewGuid().ToString('N'))
    $errFile = Join-Path $runDir ("err-{0}.tmp" -f [Guid]::NewGuid().ToString('N'))
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $Exe
    $psi.Arguments = (@($Arguments | ForEach-Object { Format-WinArg ([string]$_) }) -join ' ')
    $psi.WorkingDirectory = (Get-Location).Path
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true

    $proc = $null
    $outStream = $null
    $errStream = $null
    $cts = [Threading.CancellationTokenSource]::new()
    $timedOut = $false
    $code = 1
    try {
        $outStream = [IO.File]::Create($outFile)
        $errStream = [IO.File]::Create($errFile)
        $proc = [Diagnostics.Process]::Start($psi)
        $outTask = $proc.StandardOutput.BaseStream.CopyToAsync($outStream, 8192, $cts.Token)
        $errTask = $proc.StandardError.BaseStream.CopyToAsync($errStream, 8192, $cts.Token)

        $exited = $proc.WaitForExit($TimeoutSeconds * 1000)
        if (-not $exited) {
            $timedOut = $true
            Stop-ProcessTree $proc.Id
            $null = $proc.WaitForExit(5000)
            $code = 124
        } else {
            $code = $proc.ExitCode
        }

        try {
            if (-not [Threading.Tasks.Task]::WaitAll(@($outTask, $errTask), 2000)) {
                $cts.Cancel()
                $null = [Threading.Tasks.Task]::WaitAll(@($outTask, $errTask), 500)
            }
        } catch { }
    } finally {
        if ($proc) {
            try { $proc.StandardOutput.Close() } catch { }
            try { $proc.StandardError.Close() } catch { }
            $proc.Dispose()
        }
        $cts.Dispose()
        if ($outStream) { try { $outStream.Dispose() } catch { } }
        if ($errStream) { try { $errStream.Dispose() } catch { } }
    }

    $lines = [Collections.Generic.List[string]]::new()
    foreach ($f in @($outFile, $errFile)) {
        if (Test-Path -LiteralPath $f -PathType Leaf) {
            $text = Read-ProcessText $f
            if ($text.Length -gt 0) {
                foreach ($line in ($text -split "`r?`n")) { $lines.Add($line) }
                if ($lines.Count -gt 0 -and $lines[$lines.Count - 1] -eq '') { $lines.RemoveAt($lines.Count - 1) }
            }
            Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
        }
    }
    if ($LogPath) {
        Write-AtomicText $LogPath ($lines -join "`r`n")
    }
    if ($TailOnly -and -not $showFullOutput) {
        if ($code -ne 0 -or $timedOut) {
            $keyHits = [Collections.Generic.List[string]]::new()
            foreach ($line in $lines) {
                if ($line -match 'FAILURE:|What went wrong:|Could not resolve|Execution failed for task|A problem occurred|ERROR:') {
                    $keyHits.Add($line)
                }
            }
            $start = [Math]::Max(0, $lines.Count - 45)
            if ($keyHits.Count -gt 0) {
                $shownKey = @($keyHits | Select-Object -First 10)
                if ($start -gt 0) {
                    foreach ($hit in $shownKey) { Write-Host $hit }
                }
            }
            for ($k = $start; $k -lt $lines.Count; $k++) { Write-Host $lines[$k] }
        }
    } else {
        foreach ($line in $lines) { Write-Host $line }
    }
    return [pscustomobject]@{ ExitCode = $code; TimedOut = $timedOut }
}

function Test-PythonImport([string]$Exe, [string]$ModuleName) {
    $res = Invoke-Native $Exe @('-c', "import $ModuleName") 15 -TailOnly
    return (-not $res.TimedOut -and $res.ExitCode -eq 0)
}

function Get-PlaywrightCachePath() {
    $cache = Join-Path $HOME '.cache\codex-runtimes\codex-primary-runtime\dependencies\node\node_modules'
    if (Test-Path -LiteralPath $cache -PathType Container) { return $cache }
    return $null
}

function Get-MissingRuntime($Test) {
    switch ($Test.Mode) {
        'unittest' {
            if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
                return "找不到主站 Python：$python；请先安装主站测试环境。"
            }
            if (-not (Test-PythonImport $python 'sys')) {
                return "主站 Python 无法正常运行：$python；请检查虚拟环境或工作树联接。"
            }
        }
        'pytest' {
            if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
                return "找不到主站 Python：$python；请先安装主站测试环境。"
            }
            if (-not (Test-PythonImport $python 'pytest')) {
                return "主站 Python 缺少 pytest：$python；请先安装 pytest。"
            }
        }
        'lounge' {
            if (-not (Test-Path -LiteralPath $LoungePython -PathType Leaf)) {
                return "找不到会客室 Python：$LoungePython；请在会客室专用环境安装 .[test]，或用 -LoungePython 指定该环境。"
            }
            if (-not (Test-PythonImport $LoungePython 'pytest')) {
                return "会客室 Python 缺少 pytest：$LoungePython；请在该环境安装 .[test]。"
            }
        }
        'node' {
            $nodeCmd = Get-Command node -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if (-not $nodeCmd) {
                return 'PATH 找不到 Node.js；请安装 Node 24 或更新版本。'
            }
            $ver = & $nodeCmd.Source --version 2>$null
            if ($LASTEXITCODE -ne 0 -or "$ver" -notmatch '^v(\d+)\.' -or [int]$Matches[1] -lt 24) {
                return "Node 版本无法运行此入口：$ver；需要 Node 24 或更新版本。"
            }
            if ($Test.Browser) {
                $hasPw = ($env:PLAYWRIGHT_PATH -and (Test-Path -LiteralPath $env:PLAYWRIGHT_PATH)) -or
                    ((Get-PlaywrightCachePath) -and (Test-Path -LiteralPath (Join-Path (Get-PlaywrightCachePath) 'playwright')))
                if (-not $hasPw) {
                    $pwCheck = Invoke-Native $nodeCmd.Source @('-e', "require.resolve('playwright')") 15 -TailOnly
                    if ($pwCheck.TimedOut -or $pwCheck.ExitCode -ne 0) {
                        return '找不到 Playwright 依赖；请设置 PLAYWRIGHT_PATH 或安装 playwright 后再跑 -Profile browser。'
                    }
                }
            }
        }
        'android' {
            if ($env:JAVA_HOME) {
                foreach ($tool in @('java.exe', 'javac.exe')) {
                    if (-not (Test-Path -LiteralPath (Join-Path $env:JAVA_HOME "bin\$tool") -PathType Leaf)) {
                        return 'JAVA_HOME 未指向完整 JDK；需同时具备 java 和 javac。'
                    }
                }
            } elseif (-not (Get-Command java -CommandType Application -ErrorAction SilentlyContinue) -or
                    -not (Get-Command javac -CommandType Application -ErrorAction SilentlyContinue)) {
                return '找不到 JDK；请设置 JAVA_HOME 或把 java、javac 加入 PATH。'
            }
            foreach ($file in @('gradlew.bat', 'gradle\wrapper\gradle-wrapper.jar', 'gradle\wrapper\gradle-wrapper.properties')) {
                if (-not (Test-Path -LiteralPath (Join-Path $androidDir $file) -PathType Leaf)) {
                    return "缺少 Android Gradle Wrapper 文件：$file"
                }
            }
            if (-not (Test-Path -LiteralPath (Join-Path $androidDir 'local.properties') -PathType Leaf) -and
                    -not $env:ANDROID_HOME -and -not $env:ANDROID_SDK_ROOT) {
                return '找不到 Android SDK 配置；请设置 ANDROID_HOME 或 AionApp/local.properties。'
            }
            $aarPath = Join-Path $androidDir 'app\libs\sherpa-onnx-1.13.8.aar'
            if (-not (Test-Path -LiteralPath $aarPath -PathType Leaf)) {
                return '缺少 Android 本地依赖 AionApp/app/libs/sherpa-onnx-1.13.8.aar；在独立 worktree 中可运行 python scripts/worktree.py init <worktree> 复用主仓库 AAR，或参考 Android 本地语音打包教程准备。'
            }
        }
    }
}

function Invoke-PythonSuite($Test, [string]$ReportPath, [string]$LogPath) {
    $exe = if ($Test.Mode -eq 'lounge') { $LoungePython } else { $python }
    $arguments = @('-B', $pythonRunner, $Test.Mode, $ReportPath, '--test-timeout', [string]$TestTimeoutSeconds)
    if ($showFullOutput) { $arguments += '--verbose' }
    if ($FailFast) { $arguments += '--fail-fast' }
    if ($Test.RequireEachTarget) { $arguments += '--require-each-target' }
    $prefix = if ($Test.Mode -eq 'lounge') { 'tests/' } else { '' }
    $arguments += @($Test.Targets | ForEach-Object { $prefix + $_ })
    return Invoke-Native $exe $arguments $SuiteTimeoutSeconds -LogPath $LogPath
}

function Invoke-NodeSuite($Test, [string]$ReportPath, [string]$LogPath) {
    $node = (Get-Command node -CommandType Application | Select-Object -First 1).Source
    # 旧 -Suite js 仍能运行定向浏览器测试；fast/slow 不依赖 Playwright。
    if (-not $Profile -or $Test.Browser) {
        $cache = Get-PlaywrightCachePath
        if ($cache) {
            $env:NODE_PATH = if ($env:NODE_PATH) { "$cache;$env:NODE_PATH" } else { $cache }
            if (-not $env:PLAYWRIGHT_PATH) { $env:PLAYWRIGHT_PATH = Join-Path $cache 'playwright' }
        }
    }
    $env:AIONSHOME_TEST_REPORT = $ReportPath
    $env:AIONSHOME_TEST_VERBOSE = if ($showFullOutput) { '1' } else { '0' }
    if ($Test.RequireEachTarget) {
        $env:AIONSHOME_EXPECTED_TARGETS = (ConvertTo-Json -InputObject @($Test.Targets) -Compress)
    } else {
        [Environment]::SetEnvironmentVariable('AIONSHOME_EXPECTED_TARGETS', $null, 'Process')
    }
    $timeoutMs = [int64]$TestTimeoutSeconds * 1000
    $arguments = @(
        '--test',
        "--test-timeout=$timeoutMs",
        "--test-reporter=$nodeReporter",
        '--test-reporter-destination=stdout'
    )
    if ($showFullOutput) { $arguments += @('--test-reporter=spec', '--test-reporter-destination=stdout') }
    return Invoke-Native $node ($arguments + $Test.Targets) $SuiteTimeoutSeconds -LogPath $LogPath
}

function Invoke-AndroidSuite([string]$ReportPath, [string]$LogPath) {
    # 在 AGP 注册和配置任务后重定向 XML，否则 AGP 会覆盖报告路径。
    # 只读本次运行的 JUnit XML，旧报告或 Gradle 零退出码不能充当通过证据。
    $xmlDir = [IO.Path]::ChangeExtension($ReportPath, 'junit')
    $initScript = [IO.Path]::ChangeExtension($ReportPath, 'gradle')
    $env:AIONSHOME_TEST_JUNIT_DIR = $xmlDir
    Set-Content -LiteralPath $initScript -Encoding ASCII -Value @'
gradle.projectsEvaluated {
    gradle.rootProject.project(':app').tasks.named('testDebugUnitTest', org.gradle.api.tasks.testing.Test).configure {
        reports.junitXml.required.set(true)
        reports.junitXml.outputLocation.set(new File(System.getenv('AIONSHOME_TEST_JUNIT_DIR')))
    }
}
'@
    # 单次 Gradle 进程：常驻守护进程会沿用本轮已清理的 unit-* 临时目录，拖垮之后的验收包构建。
    $res = Invoke-Native (Join-Path $androidDir 'gradlew.bat') @(
        '--no-daemon', '--console=plain', '--no-configuration-cache', '--no-build-cache', '-I', $initScript,
        ':app:testDebugUnitTest', '--rerun'
    ) $SuiteTimeoutSeconds -LogPath $LogPath -TailOnly
    if (-not $res.TimedOut -and (Test-Path -LiteralPath $xmlDir -PathType Container)) {
        $reports = @(Get-ChildItem -LiteralPath $xmlDir -Filter 'TEST-*.xml' -File)
        if ($reports.Count) {
            $counts = @{ passed = 0; failed = 0; skipped = 0; timed_out = $false }
            foreach ($report in $reports) {
                [xml]$xml = Get-Content -LiteralPath $report.FullName -Raw -Encoding UTF8
                foreach ($case in $xml.SelectNodes('/testsuite/testcase')) {
                    if ($case.SelectSingleNode('failure|error')) {
                        $counts.failed++
                        Write-Host ("FAIL: {0}.{1}" -f $case.GetAttribute('classname'), $case.GetAttribute('name'))
                    } elseif ($case.SelectSingleNode('skipped')) { $counts.skipped++ }
                    else { $counts.passed++ }
                }
            }
            Write-AtomicText $ReportPath ($counts | ConvertTo-Json -Compress)
        }
    }
    return $res
}

function Invoke-TestSuite($Test, [string]$UnitLogPath) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $row = [pscustomobject]@{
        UnitId = $Test.UnitId; Module = $Test.Label; Mode = $Test.Mode
        Passed = $null; Failed = $null; Skipped = $null
        Seconds = 0; Status = '失败'; Ok = $false; TimedOut = $false
        ExitCode = $null; LogPath = $UnitLogPath; Resumed = $false
    }
    Write-Host ''
    Write-Host ("== {0} ==" -f $Test.Label) -ForegroundColor Cyan
    try {
        $missing = Get-MissingRuntime $Test
        if ($missing) {
            $row.Status = '环境缺失'
            Write-Host $missing -ForegroundColor Red
            return $row
        }
        if ($Test.Mode -ne 'android' -and $Test.Targets.Count -eq 0) {
            $row.Status = '无用例'
            $row.Ok = $Test.AllowEmpty
            Write-Host '没有匹配的测试文件。'
            return $row
        }
        foreach ($target in $Test.Targets) {
            $file = if ($Test.Mode -eq 'unittest' -and $target -notlike '*.py') {
                ($target -split '\.')[0] + '.py'
            } else { $target }
            if (-not (Test-Path -LiteralPath (Join-Path $Test.Root $file) -PathType Leaf)) {
                throw "测试清单引用了不存在的文件：$file"
            }
        }
        $reportPath = Join-Path $runDir "$($Test.UnitId)-raw.json"
        $runRoot = if ($Test.Mode -eq 'lounge') { $loungeDir } else { $Test.Root }
        Push-Location -LiteralPath $runRoot
        try {
            switch ($Test.Mode) {
                'android' { $exec = Invoke-AndroidSuite $reportPath $UnitLogPath }
                'node' { $exec = Invoke-NodeSuite $Test $reportPath $UnitLogPath }
                default { $exec = Invoke-PythonSuite $Test $reportPath $UnitLogPath }
            }
        } finally { Pop-Location }

        $code = $exec.ExitCode
        $row.ExitCode = $code
        $hasReport = Test-Path -LiteralPath $reportPath -PathType Leaf
        $counts = $null
        if ($hasReport) {
            $counts = Get-Content -LiteralPath $reportPath -Raw -Encoding UTF8 | ConvertFrom-Json
            foreach ($key in @('passed', 'failed', 'skipped')) {
                if (-not $counts.PSObject.Properties[$key] -or "$($counts.$key)" -notmatch '^\d+$') {
                    throw "测试报告缺少有效的 $key 计数。"
                }
            }
            $row.Passed = [int]$counts.passed
            $row.Failed = [int]$counts.failed
            $row.Skipped = [int]$counts.skipped
        }

        $reportTimedOut = ($counts -and $counts.PSObject.Properties['timed_out'] -and [bool]$counts.timed_out)
        if ($exec.TimedOut -or $code -eq 124 -or $reportTimedOut) {
            $row.TimedOut = $true
            $row.Status = '超时'
            $row.Ok = $false
            if ($null -eq $row.Passed) { $row.Passed = 0 }
            if ($null -eq $row.Skipped) { $row.Skipped = 0 }
            $row.Failed = [Math]::Max(1, $(if ($null -eq $row.Failed) { 0 } else { $row.Failed }))
            $who = if ($counts -and $counts.PSObject.Properties['failed_test'] -and $counts.failed_test) {
                "（$($counts.failed_test)）"
            } else { '' }
            Write-Host "测试超时${who}，已终止并计入失败（退出码 $code）。" -ForegroundColor Red
            return $row
        }
        if ($code -eq 125) {
            $row.Status = '资源泄漏'
            $row.Ok = $false
            if ($null -eq $row.Passed) { $row.Passed = 0 }
            if ($null -eq $row.Skipped) { $row.Skipped = 0 }
            $row.Failed = [Math]::Max(1, $(if ($null -eq $row.Failed) { 0 } else { $row.Failed }))
            Write-Host "测试结束时存在未释放的非守护线程，已计入失败（退出码 125）。" -ForegroundColor Red
            return $row
        }
        if (-not $hasReport) {
            $row.Status = if ($code -ne 0) { '异常退出' } else { '失败' }
            $row.Failed = if ($code -ne 0) { 1 } else { $null }
            throw "未生成本次测试报告（退出码 $code）。请检查上方运行环境或收集错误。"
        }

        $emptyTargets = @()
        if ($counts -and $counts.PSObject.Properties['empty_targets'] -and $counts.empty_targets) {
            $emptyTargets = @($counts.empty_targets)
        }
        $empty = ($row.Passed + $row.Failed + $row.Skipped) -eq 0
        if ($emptyTargets.Count -gt 0) {
            $row.Status = '含空文件'
            $row.Ok = $false
            Write-Host ("以下测试文件未收集到任何用例：{0}" -f ($emptyTargets -join ', ')) -ForegroundColor Red
        } elseif ($empty -and ($code -eq 0 -or ($Test.Mode -in @('pytest', 'lounge') -and $code -eq 5))) {
            $row.Status = '无用例'
            $row.Ok = $Test.AllowEmpty
            Write-Host '测试框架没有收集到用例。'
        } elseif ($code -eq 0 -and $row.Passed -gt 0 -and $row.Failed -eq 0) {
            $row.Status = '通过'
            $row.Ok = $true
        } elseif ($code -eq 0 -and $row.Failed -eq 0) {
            $row.Status = '全部跳过'
            Write-Host '没有任何实际通过的用例。' -ForegroundColor Red
        } else {
            Write-Host "测试未通过（退出码 $code）。" -ForegroundColor Red
        }
    } catch {
        Write-Host $_.Exception.Message -ForegroundColor Red
    } finally {
        $row.Seconds = $timer.Elapsed.TotalSeconds
    }
    return $row
}

$tempRoot = [IO.Path]::GetTempPath()
$driveRoot = [IO.Path]::GetPathRoot($workspace)
if ($driveRoot -and $driveRoot -notmatch '^C:\\?$') {
    $preferred = Join-Path $driveRoot 'Temp'
    if (Test-Path -LiteralPath $preferred -PathType Container) { $tempRoot = $preferred }
}
$tempRoot = (Resolve-Path -LiteralPath $tempRoot).Path
$runDir = Join-Path $tempRoot ("aionshome-tests-{0}-{1}" -f $PID, [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $runDir

$envNames = [Collections.Generic.List[string]]::new()
foreach ($var in @('AIONSHOME_DATA_DIR', 'AIONSHOME_LIFE_DIARY_ROOT', 'AIONSHOME_ACCESS_POLICY',
        'AIONSHOME_TEST_CASE_TIMEOUT', 'CODEX_HOME', 'TEMP', 'TMP', 'PYTHONIOENCODING',
        'PYTHONUTF8', 'PYTHONUNBUFFERED', 'NODE_PATH', 'PLAYWRIGHT_PATH',
        'AIONSHOME_TEST_REPORT', 'AIONSHOME_TEST_VERBOSE', 'AIONSHOME_EXPECTED_TARGETS', 'AIONSHOME_TEST_JUNIT_DIR')) {
    $envNames.Add($var)
}
$gitConfigVars = @(Get-ChildItem Env: | Where-Object { $_.Name -match '^GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+)$' } |
    Select-Object -ExpandProperty Name)
foreach ($var in $gitConfigVars) { $envNames.Add($var) }

$savedEnv = @{}
foreach ($var in $envNames) { $savedEnv[$var] = [Environment]::GetEnvironmentVariable($var, 'Process') }
$savedEncoding = [Console]::OutputEncoding
$rows = [Collections.Generic.List[object]]::new()
$hasFailures = $false

$fingerprintVersion = 2
$sharedFingerprintCache = @{}
$runtimeIdCache = @{}

function Get-FileSha256Hex([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = [IO.File]::OpenRead($Path)
        $bytes = $sha.ComputeHash($stream)
        return ([BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
    } finally {
        if ($stream) { $stream.Dispose() }
        $sha.Dispose()
    }
}

function Get-TextSha256Hex([string]$Text) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([Text.UTF8Encoding]::new($false).GetBytes($Text))
        return ([BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Collect-ScopeFiles([string]$BaseDir, [string[]]$SkipDirNames, [switch]$SkipTopLevelTests) {
    $found = [Collections.Generic.List[string]]::new()
    if (-not (Test-Path -LiteralPath $BaseDir -PathType Container)) { return $found }
    $skipSet = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($d in $SkipDirNames) { $null = $skipSet.Add($d) }
    $stack = [Collections.Generic.Stack[string]]::new()
    $stack.Push($BaseDir)
    while ($stack.Count -gt 0) {
        $dir = $stack.Pop()
        $isTop = ($dir -eq $BaseDir)
        foreach ($sub in [IO.Directory]::GetDirectories($dir)) {
            $name = [IO.Path]::GetFileName($sub)
            if (-not $skipSet.Contains($name)) { $stack.Push($sub) }
        }
        foreach ($file in [IO.Directory]::GetFiles($dir)) {
            $name = [IO.Path]::GetFileName($file)
            if ($SkipTopLevelTests -and $isTop -and $name -match '^test_.*\.(py|js)$') { continue }
            if ($name -match '\.(pyc|pyo|log|tmp)$') { continue }
            $found.Add($file)
        }
    }
    return $found
}

function Get-RuntimeIdentity([string]$Mode) {
    if ($runtimeIdCache.ContainsKey($Mode)) { return $runtimeIdCache[$Mode] }
    $id = switch ($Mode) {
        { $_ -in @('unittest', 'pytest') } {
            if (Test-Path -LiteralPath $python -PathType Leaf) {
                $ver = & $python --version 2>&1
                "$python|$ver"
            } else { 'missing-python' }
        }
        'lounge' {
            if (Test-Path -LiteralPath $LoungePython -PathType Leaf) {
                $ver = & $LoungePython --version 2>&1
                "$LoungePython|$ver"
            } else { 'missing-lounge-python' }
        }
        'node' {
            $nodeCmd = Get-Command node -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($nodeCmd) {
                $ver = & $nodeCmd.Source --version 2>&1
                "$($nodeCmd.Source)|$ver|$($env:PLAYWRIGHT_PATH)"
            } else { 'missing-node' }
        }
        'android' {
            "$($env:JAVA_HOME)|$($env:ANDROID_HOME)|$($env:ANDROID_SDK_ROOT)"
        }
        default { $Mode }
    }
    $runtimeIdCache[$Mode] = [string]$id
    return $runtimeIdCache[$Mode]
}

function Get-SharedScopeHash([string]$Mode) {
    if ($sharedFingerprintCache.ContainsKey($Mode)) { return $sharedFingerprintCache[$Mode] }
    $paths = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $skipCommon = @('.git', '.venv', '__pycache__', '.pytest_cache', 'node_modules', 'build', '.gradle',
        'data', 'uploads', 'logs', 'backups', '_ondemand_tts_backup', 'public', 'vendor', 'AionPet')

    # 运行器与脚本
    if (Test-Path -LiteralPath $PSScriptRoot -PathType Container) {
        foreach ($f in [IO.Directory]::GetFiles($PSScriptRoot)) {
            $name = [IO.Path]::GetFileName($f)
            if ($name -notmatch '\.(pyc|pyo|log|tmp)$') { $null = $paths.Add($f) }
        }
    }
    # 根目录依赖声明与配置
    foreach ($pattern in @('requirements*.txt', 'pyproject.toml', 'package.json', 'package-lock.json',
            'pytest.ini', 'setup.cfg', 'conftest.py')) {
        foreach ($f in [IO.Directory]::GetFiles($workspace, $pattern)) { $null = $paths.Add($f) }
    }

    switch ($Mode) {
        { $_ -in @('unittest', 'pytest', 'node') } {
            foreach ($f in (Collect-ScopeFiles $serverDir $skipCommon -SkipTopLevelTests)) {
                $null = $paths.Add($f)
            }
        }
        'lounge' {
            foreach ($f in (Collect-ScopeFiles $loungeDir $skipCommon)) {
                $rel = $f.Substring($loungeDir.Length).TrimStart('\', '/')
                if ($rel -notmatch '^tests[\\/]test_.*\.py$') { $null = $paths.Add($f) }
            }
        }
        'android' {
            foreach ($f in (Collect-ScopeFiles $androidDir $skipCommon)) {
                $null = $paths.Add($f)
            }
        }
    }

    $sorted = @($paths) | Sort-Object -CaseSensitive:$false
    $sb = [Text.StringBuilder]::new()
    foreach ($p in $sorted) {
        $rel = if ($p.StartsWith($workspace, [StringComparison]::OrdinalIgnoreCase)) {
            $p.Substring($workspace.Length).TrimStart('\', '/')
        } else { $p }
        $null = $sb.Append($rel).Append("`0").Append((Get-FileSha256Hex $p)).Append("`n")
    }
    $hash = Get-TextSha256Hex $sb.ToString()
    $sharedFingerprintCache[$Mode] = $hash
    return $hash
}

function Get-UnitValidityFingerprint($Test) {
    try {
        $sharedHash = Get-SharedScopeHash $Test.Mode
        $targetFiles = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
        $queue = [Collections.Generic.Queue[string]]::new()

        foreach ($target in $Test.Targets) {
            $file = if ($Test.Mode -eq 'unittest' -and $target -notlike '*.py') {
                ($target -split '\.')[0] + '.py'
            } else { $target }
            $full = Join-Path $Test.Root $file
            if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { return $null }
            if ($targetFiles.Add($full)) { $queue.Enqueue($full) }
        }

        # 追踪目标测试文件直接/间接引用的同目录 test_* 辅助模块，防止改辅助测试漏跑依赖方。
        while ($queue.Count -gt 0) {
            $curr = $queue.Dequeue()
            $text = [IO.File]::ReadAllText($curr, [Text.UTF8Encoding]::new($false))
            if ($curr -like '*.py') {
                foreach ($m in [regex]::Matches($text, '(?m)^\s*(?:from|import)\s+(test_[A-Za-z0-9_]+)')) {
                    $dep = Join-Path $Test.Root ($m.Groups[1].Value + '.py')
                    if ((Test-Path -LiteralPath $dep -PathType Leaf) -and $targetFiles.Add($dep)) {
                        $queue.Enqueue($dep)
                    }
                }
            } elseif ($curr -like '*.js') {
                foreach ($m in [regex]::Matches($text, "require\(\s*['""]\.\/(test_[^'""]+)['""]\s*\)")) {
                    $name = $m.Groups[1].Value
                    if ($name -notlike '*.js') { $name += '.js' }
                    $dep = Join-Path $Test.Root $name
                    if ((Test-Path -LiteralPath $dep -PathType Leaf) -and $targetFiles.Add($dep)) {
                        $queue.Enqueue($dep)
                    }
                }
            }
        }

        $sb = [Text.StringBuilder]::new()
        foreach ($p in (@($targetFiles) | Sort-Object -CaseSensitive:$false)) {
            $rel = if ($p.StartsWith($workspace, [StringComparison]::OrdinalIgnoreCase)) {
                $p.Substring($workspace.Length).TrimStart('\', '/')
            } else { $p }
            $null = $sb.Append($rel).Append("`0").Append((Get-FileSha256Hex $p)).Append("`n")
        }
        $targetHash = Get-TextSha256Hex $sb.ToString()
        $meta = [ordered]@{
            v = $fingerprintVersion
            unitId = $Test.UnitId
            mode = $Test.Mode
            browser = [bool]$Test.Browser
            targets = @($Test.Targets)
            testTimeoutSeconds = $TestTimeoutSeconds
            suiteTimeoutSeconds = $SuiteTimeoutSeconds
            failFast = [bool]$FailFast
            runtime = (Get-RuntimeIdentity $Test.Mode)
            sharedHash = $sharedHash
            targetHash = $targetHash
        }
        return Get-TextSha256Hex ($meta | ConvertTo-Json -Depth 4 -Compress)
    } catch {
        return $null
    }
}

function Get-GitMeta([string]$RepoRoot) {
    $commit = 'unknown'
    $dirty = $null
    try {
        $head = & git -C $RepoRoot rev-parse HEAD 2>$null
        if ($LASTEXITCODE -eq 0 -and $head) { $commit = "$head".Trim() }
        $st = & git -C $RepoRoot status --porcelain 2>$null
        if ($LASTEXITCODE -eq 0) { $dirty = ([string]::IsNullOrWhiteSpace(($st -join "`n")) -eq $false) }
    } catch { }
    return [ordered]@{ commit = $commit; dirty = $dirty }
}

$activePath = if ($CheckpointDir) { Join-Path $CheckpointDir 'active.json' } else { '' }
$gitMeta = [ordered]@{ commit = 'unknown'; dirty = $null }

function Save-CheckpointSummary([string]$Dir, $AllRows, [object]$ExitCode = $null) {
    $sumPassed = 0; $sumFailed = 0; $sumSkipped = 0; $timedOutUnits = 0; $unitSecSum = 0.0
    $reused = [Collections.Generic.List[string]]::new()
    $rerun = [Collections.Generic.List[string]]::new()
    foreach ($r in $AllRows) {
        if ($null -ne $r.Passed) { $sumPassed += [int]$r.Passed }
        if ($null -ne $r.Failed) { $sumFailed += [int]$r.Failed }
        if ($null -ne $r.Skipped) { $sumSkipped += [int]$r.Skipped }
        if ($r.TimedOut) { $timedOutUnits++ }
        $unitSecSum += [double]$r.Seconds
        if ($r.Resumed) { $reused.Add($r.UnitId) } else { $rerun.Add($r.UnitId) }
    }
    $nowIso = [DateTimeOffset]::Now.ToString('o')
    $payload = [ordered]@{
        startedAt = $startedAt
        updatedAt = $nowIso
        finishedAt = $(if ($null -ne $ExitCode) { $nowIso } else { $null })
        exitCode = $ExitCode
        workspace = $workspace
        gitCommit = $gitMeta.commit
        gitDirty = $gitMeta.dirty
        command = $invokedCommand
        fingerprintVersion = $fingerprintVersion
        elapsedSeconds = [Math]::Round($total.Elapsed.TotalSeconds, 2)
        unitSecondsSum = [Math]::Round($unitSecSum, 2)
        reusedUnits = @($reused)
        rerunUnits = @($rerun)
        totals = [ordered]@{
            passed = $sumPassed; failed = $sumFailed; skipped = $sumSkipped
            timedOutUnits = $timedOutUnits
            units = $AllRows.Count
            failedUnits = @($AllRows | Where-Object { -not $_.Ok }).Count
        }
        units = @($AllRows | ForEach-Object {
            [ordered]@{
                unitId = $_.UnitId; module = $_.Module; mode = $_.Mode
                passed = $_.Passed; failed = $_.Failed; skipped = $_.Skipped
                seconds = [Math]::Round([double]$_.Seconds, 2)
                status = $_.Status; ok = [bool]$_.Ok; timedOut = [bool]$_.TimedOut
                exitCode = $_.ExitCode; resumed = [bool]$_.Resumed; logPath = $_.LogPath
            }
        })
    }
    Write-AtomicText (Join-Path $Dir 'summary.json') ($payload | ConvertTo-Json -Depth 6)
}

try {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $OutputEncoding = [Console]::OutputEncoding
    $env:PYTHONIOENCODING = 'utf-8'
    $env:PYTHONUTF8 = '1'
    $env:PYTHONUNBUFFERED = '1'
    $env:AIONSHOME_TEST_CASE_TIMEOUT = [string]$TestTimeoutSeconds
    [Environment]::SetEnvironmentVariable('AIONSHOME_ACCESS_POLICY', $null, 'Process')
    foreach ($var in $gitConfigVars) {
        [Environment]::SetEnvironmentVariable($var, $null, 'Process')
    }
    $gitMeta = Get-GitMeta $workspace
    $env:TEMP = $runDir
    $env:TMP = $runDir

    if ($PreflightOnly) {
        $seen = @{}
        $preflightFailed = $false
        foreach ($item in $plan) {
            $key = "$($item.Mode):$($item.Browser)"
            if ($seen.ContainsKey($key)) { continue }
            $seen[$key] = $true
            $missing = Get-MissingRuntime $item
            if ($missing) {
                $preflightFailed = $true
                Write-Host ("PREFLIGHT FAIL [{0}]: {1}" -f $item.Label, $missing) -ForegroundColor Red
            } else {
                Write-Host ("PREFLIGHT OK [{0}]" -f $item.Label) -ForegroundColor Green
            }
        }
        $hasFailures = $preflightFailed
    } else {
        if ($CheckpointDir) {
            $null = New-Item -ItemType Directory -Path $CheckpointDir -Force
            $CheckpointDir = (Resolve-Path -LiteralPath $CheckpointDir).Path
            $manifestPath = Join-Path $CheckpointDir 'manifest.json'
            $currentManifest = @($plan | ForEach-Object {
                [ordered]@{ unitId = $_.UnitId; mode = $_.Mode; targets = @($_.Targets) }
            })
            $currentJson = ConvertTo-Json -InputObject $currentManifest -Depth 4 -Compress
            if ($Resume) {
                if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
                    throw "断点续跑失败：找不到检查点清单 $manifestPath。"
                }
                $savedObj = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $savedJson = ConvertTo-Json -InputObject @($savedObj) -Depth 4 -Compress
                if ($savedJson -ne $currentJson) {
                    throw "断点续跑失败：当前测试计划与检查点清单 $manifestPath 不一致，请更换新目录。"
                }
            } else {
                Write-AtomicText $manifestPath (ConvertTo-Json -InputObject $currentManifest -Depth 4)
            }
        }

        for ($i = 0; $i -lt $plan.Count; $i++) {
            $test = $plan[$i]
            $unitCheckpoint = if ($CheckpointDir) { Join-Path $CheckpointDir "$($test.UnitId).json" } else { '' }
            $unitLog = if ($CheckpointDir) { Join-Path $CheckpointDir "$($test.UnitId).log" } else { '' }
            $unitFingerprint = if ($CheckpointDir) { Get-UnitValidityFingerprint $test } else { $null }

            if ($Resume -and $unitCheckpoint -and (Test-Path -LiteralPath $unitCheckpoint -PathType Leaf)) {
                $cached = $null
                $reuseReason = ''
                try {
                    $cached = Get-Content -LiteralPath $unitCheckpoint -Raw -Encoding UTF8 | ConvertFrom-Json
                } catch {
                    $reuseReason = '检查点文件损坏，重新执行'
                }
                $canReuse = $false
                if ($cached) {
                    $hasFp = $cached.PSObject.Properties['fingerprint'] -and $cached.fingerprint -and
                        $cached.PSObject.Properties['fingerprintVersion'] -and ([int]$cached.fingerprintVersion -eq $fingerprintVersion)
                    if (-not [bool]$cached.ok) {
                        $reuseReason = '上次未通过，重新执行'
                    } elseif (-not $unitFingerprint -or -not $hasFp) {
                        $reuseReason = '缺少有效指纹，重新执行'
                    } elseif ([string]$cached.fingerprint -ne $unitFingerprint) {
                        $reuseReason = '代码/配置/参数已变化，重新执行'
                    } else {
                        $canReuse = $true
                    }
                }
                if ($canReuse) {
                    $row = [pscustomobject]@{
                        UnitId = $test.UnitId; Module = $test.Label; Mode = $test.Mode
                        Passed = $cached.passed; Failed = $cached.failed; Skipped = $cached.skipped
                        Seconds = [double]$cached.seconds; Status = "$($cached.status) (续跑复用)"
                        Ok = $true; TimedOut = $false
                        ExitCode = $cached.exitCode; LogPath = $cached.logPath; Resumed = $true
                    }
                    $rows.Add($row)
                    Write-Host ''
                    Write-Host ("== {0} == [续跑复用有效检查点]" -f $test.Label) -ForegroundColor DarkCyan
                    continue
                } elseif ($reuseReason) {
                    Write-Host ''
                    Write-Host ("[{0}] {1}" -f $test.Label, $reuseReason) -ForegroundColor Yellow
                }
            }

            if ($FailFast -and $hasFailures) {
                $rows.Add([pscustomobject]@{
                    UnitId = $test.UnitId; Module = $test.Label; Mode = $test.Mode
                    Passed = $null; Failed = $null; Skipped = $null
                    Seconds = 0; Status = '未运行'; Ok = $false; TimedOut = $false
                    ExitCode = $null; LogPath = ''; Resumed = $false
                })
                continue
            }

            # 每个子套件/分片单独的数据、日记和 Codex 临时目录；不会触碰正式 chat.db 或 Obsidian。
            $unitTemp = Join-Path $runDir ("unit-{0:000}" -f $i)
            $env:TEMP = $unitTemp
            $env:TMP = $unitTemp
            $env:AIONSHOME_DATA_DIR = Join-Path $unitTemp 'data'
            $env:AIONSHOME_LIFE_DIARY_ROOT = Join-Path $unitTemp 'life-diary'
            $env:CODEX_HOME = Join-Path $unitTemp 'codex'
            $null = New-Item -ItemType Directory -Path $env:AIONSHOME_DATA_DIR, $env:AIONSHOME_LIFE_DIARY_ROOT, $env:CODEX_HOME -Force

            if ($activePath) {
                $hb = [ordered]@{
                    unitId = $test.UnitId; module = $test.Label; mode = $test.Mode
                    index = ($i + 1); total = $plan.Count; pid = $PID
                    startedAt = [DateTimeOffset]::Now.ToString('o')
                    gitCommit = $gitMeta.commit; gitDirty = $gitMeta.dirty
                }
                Write-AtomicText $activePath ($hb | ConvertTo-Json -Depth 3)
            }
            $row = Invoke-TestSuite $test $unitLog
            $rows.Add($row)
            if (-not $row.Ok) { $hasFailures = $true }

            if ($unitCheckpoint) {
                $unitPayload = [ordered]@{
                    unitId = $row.UnitId; module = $row.Module; mode = $row.Mode
                    targets = @($test.Targets)
                    fingerprintVersion = $fingerprintVersion
                    fingerprint = $unitFingerprint
                    passed = $row.Passed; failed = $row.Failed; skipped = $row.Skipped
                    seconds = [Math]::Round([double]$row.Seconds, 2)
                    status = $row.Status; ok = [bool]$row.Ok; timedOut = [bool]$row.TimedOut
                    exitCode = $row.ExitCode; logPath = $row.LogPath
                }
                Write-AtomicText $unitCheckpoint ($unitPayload | ConvertTo-Json -Depth 4)
                Save-CheckpointSummary $CheckpointDir $rows
            }
        }

        Write-Host ''
        $rows | Format-Table -AutoSize -Property @(
            @{ Label = '模块'; Expression = { $_.Module } },
            @{ Label = '通过'; Expression = { if ($null -eq $_.Passed) { '-' } else { $_.Passed } } },
            @{ Label = '失败'; Expression = { if ($null -eq $_.Failed) { '-' } else { $_.Failed } } },
            @{ Label = '跳过'; Expression = { if ($null -eq $_.Skipped) { '-' } else { $_.Skipped } } },
            @{ Label = '耗时'; Expression = { '{0:N2}s' -f $_.Seconds } },
            @{ Label = '状态'; Expression = { $_.Status } }
        ) | Out-Host
        if (-not @($rows | Where-Object { $_.Passed -gt 0 }).Count) { $hasFailures = $true }
        $exitCode = if ($hasFailures) { 1 } else { 0 }
        if ($CheckpointDir) {
            Save-CheckpointSummary $CheckpointDir $rows $exitCode
            if ($activePath -and (Test-Path -LiteralPath $activePath -PathType Leaf)) {
                Remove-Item -LiteralPath $activePath -Force -ErrorAction SilentlyContinue
            }
            Write-Host ("CHECKPOINT: {0}" -f (Join-Path $CheckpointDir 'summary.json'))
        }
        $shortCommit = if ($gitMeta.commit.Length -ge 7) { $gitMeta.commit.Substring(0, 7) } else { $gitMeta.commit }
        $dirtyLabel = if ($null -eq $gitMeta.dirty) { 'unknown' } elseif ($gitMeta.dirty) { 'true' } else { 'false' }
        Write-Host ("META: commit={0} dirty={1} started={2} exit={3}" -f $shortCommit, $dirtyLabel, $startedAt, $exitCode)
        $outcome = if ($hasFailures) { 'FAIL' } else { 'PASS' }
        Write-Host ('RESULT: {0} ({1:N2}s)' -f $outcome, $total.Elapsed.TotalSeconds)
    }
} finally {
    if ($activePath -and (Test-Path -LiteralPath $activePath -PathType Leaf)) {
        Remove-Item -LiteralPath $activePath -Force -ErrorAction SilentlyContinue
    }
    [Console]::OutputEncoding = $savedEncoding
    foreach ($var in $envNames) { [Environment]::SetEnvironmentVariable($var, $savedEnv[$var], 'Process') }
    $resolvedRun = Resolve-Path -LiteralPath $runDir -ErrorAction SilentlyContinue
    if ($resolvedRun -and (Split-Path -Parent $resolvedRun.Path) -eq $tempRoot -and
            (Split-Path -Leaf $resolvedRun.Path) -like "aionshome-tests-$PID-*") {
        Remove-Item -LiteralPath $resolvedRun.Path -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $resolvedRun.Path) {
            Write-Host ("[WARN] 测试临时目录未完全清理（可能仍有子进程占用）：{0}" -f $resolvedRun.Path) -ForegroundColor Yellow
        }
    }
}
if ($hasFailures) { exit 1 }
exit 0
