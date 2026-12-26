[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Build', 'Install', 'Connect', 'Disconnect', 'Uninstall')]
    [string]$Action,
    [string]$Serial,
    [int]$Port,
    [string]$Apk,
    [string]$Gradle,
    [switch]$Offline
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$appDir = Join-Path $repo 'AionApp'
$package = 'com.aion.chat.acceptance'

if ($Action -eq 'Build') {
    if (-not $Gradle) { $Gradle = Join-Path $appDir 'gradlew.bat' }
    $arguments = @(':app:assembleAcceptance')
    if ($Offline) { $arguments += '--offline' }
    Push-Location -LiteralPath $appDir
    try {
        & $Gradle @arguments
        if ($LASTEXITCODE -ne 0) { throw "验收包构建失败（$LASTEXITCODE）" }
    } finally {
        Pop-Location
    }
    return
}

$sdkHomes = @($env:ANDROID_HOME, $env:ANDROID_SDK_ROOT)
$localProperties = Join-Path $appDir 'local.properties'
if (Test-Path -LiteralPath $localProperties) {
    $sdkLine = Get-Content -LiteralPath $localProperties | Where-Object { $_ -match '^sdk\.dir=' } | Select-Object -First 1
    if ($sdkLine) { $sdkHomes += $sdkLine.Substring(8).Trim().Replace('\:', ':').Replace('\\', '\') }
}
$sdkHomes = $sdkHomes | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Container) } | Select-Object -Unique
$adbExe = $env:ADB
if (-not $adbExe) {
    $adbExe = $sdkHomes | ForEach-Object { Join-Path $_ 'platform-tools/adb.exe' } |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
if (-not $adbExe) {
    $adbExe = (Get-Command adb.exe -CommandType Application -ErrorAction SilentlyContinue).Source
}
if (-not $adbExe) { throw '找不到 adb.exe，请配置 Android SDK 或 ADB 环境变量。' }

$deviceRows = & $adbExe devices
if ($LASTEXITCODE -ne 0) { throw '无法读取 ADB 设备。' }
$online = @($deviceRows | Where-Object { $_ -match '^\S+\s+device\s*$' } | ForEach-Object { ($_ -split '\s+')[0] })
if (-not $Serial) {
    if ($online.Count -ne 1) { throw '请连接一台已授权的真机，或用 -Serial 指定设备。' }
    $Serial = $online[0]
}
if ($online -cnotcontains $Serial) { throw '指定的设备没有连接或尚未授权。' }

function Invoke-AcceptanceAdb {
    $result = & $adbExe -s $Serial @args
    if ($LASTEXITCODE -ne 0) { throw "验收设备上的 ADB 操作失败（$LASTEXITCODE）" }
    $result
}

if ($Action -eq 'Install') {
    if (-not $Apk) { $Apk = Join-Path $appDir 'app/build/outputs/apk/acceptance/app-acceptance.apk' }
    $Apk = (Resolve-Path -LiteralPath $Apk).ProviderPath
    $aapt = $sdkHomes | ForEach-Object {
        $toolsDir = Join-Path $_ 'build-tools'
        if (Test-Path -LiteralPath $toolsDir) { Get-ChildItem -LiteralPath $toolsDir -Directory }
    } | Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName 'aapt.exe' } |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $aapt) { throw '需要 Android SDK build-tools 的 aapt.exe 来核对验收包的包名。' }
    $badging = & $aapt dump badging $Apk
    if ($LASTEXITCODE -ne 0 -or -not ($badging -cmatch "^package: name='$([regex]::Escape($package))'")) {
        throw "拒绝安装：APK 不是 $package。"
    }
    if ($PSCmdlet.ShouldProcess("$package on $Serial", '安装或更新验收 APK')) {
        Invoke-AcceptanceAdb install -r -t $Apk
    }
    return
}

if ($Action -eq 'Uninstall') {
    if ($PSCmdlet.ShouldProcess("$package on $Serial", '卸载验收 APK（清除验收包本地数据）')) {
        Invoke-AcceptanceAdb uninstall $package
    }
    return
}

if ($Port -lt 1024 -or $Port -gt 65535 -or $Port -eq 8080) {
    throw '请指定隔离实例的端口（1024–65535，不含现役 8080）。'
}
$mapping = "tcp:$Port"
$rows = @(Invoke-AcceptanceAdb reverse --list)
$matching = @($rows | Where-Object { $_ -match "\s$([regex]::Escape($mapping))\s+\S+\s*$" })
$exact = $matching.Count -eq 1 -and $matching[0] -match "\s$([regex]::Escape($mapping))\s+$([regex]::Escape($mapping))\s*$"
if ($matching.Count -and -not $exact) { throw "设备端口 $Port 已转发到其他目标，未改动。" }

if ($Action -eq 'Disconnect') {
    if ($exact -and $PSCmdlet.ShouldProcess("$mapping on $Serial", '移除本轮 USB 转发')) {
        Invoke-AcceptanceAdb reverse --remove $mapping
    }
    return
}

$listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
if (-not ($listeners | Where-Object LocalAddress -EQ '127.0.0.1') -or
    ($listeners | Where-Object LocalAddress -NotIn @('127.0.0.1', '::1'))) {
    throw "请先将本次隔离实例启动在 127.0.0.1:$Port；不能转发其他监听地址。"
}
if (-not $exact -and $PSCmdlet.ShouldProcess("$mapping on $Serial", '建立隔离实例的 USB 转发')) {
    Invoke-AcceptanceAdb reverse --no-rebind $mapping $mapping
}
Write-Output "请在手机打开「小家验收」并连接：http://127.0.0.1:$Port/chat"
