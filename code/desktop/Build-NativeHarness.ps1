param([Parameter(Mandatory)][string]$OutputDirectory)

$ErrorActionPreference = 'Stop'
$source = $PSScriptRoot
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
    throw 'Windows x64 .NET Framework 4.x compiler is required.'
}
$directory = [IO.Path]::GetFullPath($OutputDirectory)
if (Test-Path -LiteralPath $directory) { throw 'Choose a new output directory.' }
New-Item -ItemType Directory -Path $directory | Out-Null
$exe = Join-Path $directory 'NativeHarness.exe'

& $compiler /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 "/out:$exe" "/win32manifest:$source/app.manifest" `
    "/win32icon:$source/NativeHarness.ico" "/resource:$source/NativeHarness.ico,NativeDesktop.AppIcon" `
    /reference:System.dll /reference:System.Core.dll /reference:System.Drawing.dll `
    /reference:System.Windows.Forms.dll /reference:System.Net.Http.dll /reference:System.Security.dll `
    /reference:System.Web.Extensions.dll (Join-Path $source 'NativeHarness.cs') (Join-Path $source 'ConsoleApi.cs') `
    (Join-Path $source 'DesktopTheme.cs') (Join-Path $source 'DashboardPages.cs') `
    (Join-Path $source 'Account404Api.cs') (Join-Path $source 'Account404Dialog.cs') (Join-Path $source 'AccountUsagePage.cs') `
    (Join-Path $source 'NodeUsage.cs') (Join-Path $source 'WorkBuddyAccount.cs')
if ($LASTEXITCODE -ne 0) { throw 'Native Harness desktop compilation failed.' }
Copy-Item -LiteralPath (Join-Path $source 'NativeHarness.exe.config') -Destination $directory
Copy-Item -LiteralPath (Join-Path $source 'README.md') -Destination $directory
Copy-Item -LiteralPath (Join-Path $source 'native-desktop.example.json') -Destination $directory
Copy-Item -LiteralPath (Join-Path $source '../../blueprint/WORKBUDDY-LOGIN-STATUS.md') -Destination $directory
$management = New-Item -ItemType Directory -Path (Join-Path $directory 'management')
$module = New-Item -ItemType Directory -Path (Join-Path $management.FullName 'native_harness_api')
foreach ($name in @('public_harness_auth_status.py', 'workbuddy_auth_console.py', 'workbuddy_account_actions.py',
                    'public_harness_login.py', 'public_harness_login_protocol.py', 'public_harness_catalog_protocol.py',
                    'public_harness_runtime_assets.py', 'workbuddy_named_pipe.mjs', 'workbuddy_agent_usage.mjs')) {
    Copy-Item -LiteralPath (Join-Path $source "../tools/$name") -Destination $management.FullName
}
Copy-Item -LiteralPath (Join-Path $source '../src/native_harness_api/public_sfe_session.py') -Destination $module.FullName
Get-FileHash -LiteralPath $exe -Algorithm SHA256
