# 發版前閘門：Python 版（src）與手機版（erp.js）查同一批真實 ERP 資料，逐筆比對。需在公司內網、有 node 與 python。
# 用法：pwsh -File tools\compat\run.ps1 [-Cache]
param([string]$Python = 'python', [switch]$Cache)
$root = Resolve-Path "$PSScriptRoot\..\.."; $t = $env:TEMP
$src = "$root\src"; $rt = "$root\dist\ERP搜尋\runtime"; $js = "$root\android\assets\erp.js"
$a = "$t\compat_py.json"; $b = "$t\compat_js.json"
& $Python "$PSScriptRoot\pyrun.py" $src $rt $a @(if ($Cache) { '--cache' }); if ($LASTEXITCODE) { exit $LASTEXITCODE }
node "$PSScriptRoot\jsrun.js" $js $src $rt $a $b; if ($LASTEXITCODE) { exit $LASTEXITCODE }
& $Python "$PSScriptRoot\cmp.py" $a $b; exit $LASTEXITCODE
