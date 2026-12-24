# 建置「ERP 搜尋」分享版：dist\ERP搜尋\（免安裝 Python／Java）＋ ERP搜尋.zip
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File build.ps1 -Python <python.exe（需已 pip install pyinstaller）>
param([Parameter(Mandatory)][string]$Python)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$jdk  = 'C:\ProgramData\ARTS_AutoLogin\jdbc\jdk'
$jt   = 'C:\ProgramData\ARTS_AutoLogin\jdbc\jt400.jar'
$work = Join-Path $here 'build'
$dist = Join-Path $here 'dist'
$app  = Join-Path $dist 'ERP搜尋'
Remove-Item $work, $dist -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $work | Out-Null

# 1) Python GUI → exe（onedir，無主控台視窗）
& $Python -m PyInstaller --noconfirm --clean --windowed --onedir --name 'ERP搜尋' `
    --distpath $dist --workpath $work --specpath $work `
    --paths (Join-Path $here 'src') (Join-Path $here 'src\erp_search_gui.py')
if ($LASTEXITCODE) { throw 'PyInstaller 失敗' }

# 2) 精簡 Java 執行環境（jlink，只含 jt400 需要的模組）
$rt = Join-Path $app 'runtime'
New-Item -ItemType Directory -Force $rt | Out-Null
& "$jdk\bin\jlink.exe" --add-modules java.base,java.desktop,java.naming,java.security.jgss,java.sql,jdk.crypto.ec,jdk.charsets,jdk.localedata `
    --include-locales en,zh --strip-debug --no-header-files --no-man-pages --compress=2 --output (Join-Path $rt 'jre')
if ($LASTEXITCODE) { throw 'jlink 失敗' }

# 3) 查詢服務
Copy-Item $jt $rt
& "$jdk\bin\javac.exe" -encoding UTF-8 --release 17 -cp $jt -d $rt (Join-Path $here 'src\ErpServer.java')
if ($LASTEXITCODE) { throw 'javac 失敗' }
Copy-Item (Join-Path $here '使用說明.txt') $app
Copy-Item (Join-Path $here 'src\ERP搜尋網頁版.cmd') $app

# 4) 打包 zip
$zip = Join-Path $dist 'ERP搜尋.zip'
Compress-Archive -Path $app -DestinationPath $zip -Force
'{0:N1} MB  {1}' -f ((Get-Item $zip).Length / 1MB), $zip
# 發版時把這個 .sha256 一起傳（資產名 ERP-search.zip.sha256），電腦版自動更新會驗證
(Get-FileHash $zip -Algorithm SHA256).Hash.ToLower() | Set-Content -Encoding ascii "$zip.sha256"
