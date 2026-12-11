# 建置「ERP 搜尋」手機版 APK（Android 8.0 以上）→ dist\ERP-search.apk
# 不用 Gradle：aapt2 → javac → d8 → zipalign → apksigner（Android SDK build-tools 34）。
# 用法：pwsh -File android\build-android.ps1 [-Version 1.0] [-Code 1]
# 簽章金鑰放在 %USERPROFILE%\.erp-search\（不進 git）。之後發新版一定要用同一把，手機才能直接覆蓋更新，請備份。
param([string]$Version = '1.0', [int]$Code = 1, [string]$Sdk = "$env:USERPROFILE\tools\android-sdk",
      [string]$KeyDir = (Join-Path $env:USERPROFILE '.erp-search'), [switch]$NewKey)
$ErrorActionPreference = 'Stop'
$dist = Join-Path (Split-Path $PSScriptRoot) 'dist'
# aapt2 不認中文路徑 → 複製到英文暫存資料夾建置
$here = Join-Path $env:TEMP 'erp-search-android'
Remove-Item $here -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $here | Out-Null
foreach ($d in 'res', 'assets', 'src', 'AndroidManifest.xml') { Copy-Item (Join-Path $PSScriptRoot $d) $here -Recurse }
$jdk  = 'C:\ProgramData\ARTS_AutoLogin\jdbc\jdk'
$jt   = 'C:\ProgramData\ARTS_AutoLogin\jdbc\jt400.jar'
$bt   = "$Sdk\build-tools\34.0.0"
$plat = "$Sdk\platforms\android-34\android.jar"
$out  = Join-Path $here 'build'
foreach ($f in "$bt\aapt2.exe", $plat, $jt) { if (-not (Test-Path $f)) { throw "找不到 $f" } }
Remove-Item $out -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $out, "$out\classes", "$out\dex", $dist | Out-Null
function Check($what) { if ($LASTEXITCODE) { throw "$what 失敗" } }

# 1) 資源＋畫面（assets）→ base.apk
& "$bt\aapt2.exe" compile --dir (Join-Path $here 'res') -o "$out\res.zip"; Check 'aapt2 compile'
& "$bt\aapt2.exe" link -I $plat --manifest (Join-Path $here 'AndroidManifest.xml') -A (Join-Path $here 'assets') `
    --min-sdk-version 26 --target-sdk-version 34 --version-code $Code --version-name $Version -o "$out\base.apk" "$out\res.zip"; Check 'aapt2 link'

# 2) Java → class → dex（含 jt400）
$src = Get-ChildItem (Join-Path $here 'src') -Recurse -Filter *.java | ForEach-Object FullName
& "$jdk\bin\javac.exe" -encoding UTF-8 -source 8 -target 8 '-Xlint:-options' -bootclasspath "$plat;$bt\core-lambda-stubs.jar" -classpath $jt -d "$out\classes" $src; Check 'javac'
& "$jdk\bin\jar.exe" cf "$out\app.jar" -C "$out\classes" .; Check 'jar'
$env:JAVA_HOME = $jdk
& "$bt\d8.bat" --release --min-api 26 --lib $plat --output "$out\dex" "$out\app.jar" $jt 2>&1 |
    Where-Object { $_ -notmatch 'Missing class|^Warning|^\s*$' }; Check 'd8'

# 3) dex 放進 apk → 對齊 → 簽章
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$z = [IO.Compression.ZipFile]::Open("$out\base.apk", 'Update')
try { Get-ChildItem "$out\dex" -Filter *.dex | ForEach-Object { [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($z, $_.FullName, $_.Name) } }
finally { $z.Dispose() }
& "$bt\zipalign.exe" -p -f 4 "$out\base.apk" "$out\aligned.apk"; Check 'zipalign'

$kd = $KeyDir
$ks = Join-Path $kd 'release.jks'; $kp = Join-Path $kd 'release.pass'
if (-not (Test-Path $ks) -and -not $NewKey) {
    throw "找不到簽章金鑰 $ks。發新版一定要用原本那把（否則手機無法覆蓋更新），請用 -KeyDir 指定；真的要建新金鑰才加 -NewKey"
}
if (-not (Test-Path $ks)) {
    New-Item -ItemType Directory -Force $kd | Out-Null
    $pw = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ })
    Set-Content -NoNewline -Encoding ascii $kp $pw
    & "$jdk\bin\keytool.exe" -genkeypair -keystore $ks -alias erp -keyalg RSA -keysize 2048 -validity 10000 `
        '-storepass:file' $kp '-keypass:file' $kp -dname 'CN=ERP Search' 2>&1 | Out-Null; Check 'keytool'
}
$apk = Join-Path $dist 'ERP-search.apk'
& "$bt\apksigner.bat" sign --ks $ks --ks-key-alias erp --ks-pass "file:$kp" --out $apk "$out\aligned.apk"; Check 'apksigner'
& "$bt\apksigner.bat" verify $apk; Check 'apksigner verify'
'{0:N1} MB  {1}' -f ((Get-Item $apk).Length / 1MB), $apk
