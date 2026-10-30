param(
  [switch]$ChatTest,
  [string]$Bot    = "C:\apps\VintedParsWinDoc",
  [string]$Domain = "omni.z4r91.pp.ua"
)
$ErrorActionPreference = "SilentlyContinue"
$script:fail = 0; $script:warn = 0

function Say($lvl, $msg) {
  if ($lvl -eq "WARN") { $script:warn++ }
  if ($lvl -eq "FAIL") { $script:fail++ }
  "{0,-7}{1}" -f "[$lvl]", $msg
}
function Head($t) { ""; "== $t ==" }
function Http($url, $key, $proxy) {
  $a = @("-s","-o","NUL","-w","%{http_code}","-m","12")
  if ($proxy) { $a += @("-x",$proxy) }
  if ($key)   { $a += @("-H","Authorization: Bearer $key") }
  $a += $url
  $c = & curl.exe @a
  if (-not $c) { "000" } else { "$c" }
}
$envf = Join-Path $Bot ".env"
function EnvVal($n) {
  $l = Get-Content $envf | Where-Object { $_ -match "^\s*$n\s*=" } | Select-Object -First 1
  if ($l) { ($l -split '=',2)[1].Trim().Trim('"').Trim("'") }
}

# ---------- 1. SYSTEM ----------
Head "SYSTEM"
$os = Get-CimInstance Win32_OperatingSystem
"Server time: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')   Last boot: $($os.LastBootUpTime)"
$c = Get-PSDrive C
$freeGb = [math]::Round($c.Free/1GB,1)
if ($freeGb -lt 5) { Say WARN "C: free space $freeGb GB" } else { Say OK "C: free space $freeGb GB" }

# ---------- 2. SSH ----------
Head "SSH"
$svc = Get-Service sshd
if ($svc.Status -eq "Running") { Say OK "sshd running" } else { Say FAIL "sshd status: $($svc.Status)" }
$pa = Select-String -Path C:\ProgramData\ssh\sshd_config -Pattern '^\s*PasswordAuthentication' | Select-Object -First 1
if ($pa) { "sshd_config: $($pa.Line.Trim())" } else { "sshd_config: PasswordAuthentication not set (default = yes)" }
$ak = (Get-Content C:\ProgramData\ssh\administrators_authorized_keys | Where-Object { $_ -match '^ssh-' }).Count
if ($ak -ge 1) { Say OK "administrators_authorized_keys: $ak key(s)" } else { Say FAIL "no keys in administrators_authorized_keys" }

# ---------- 3. OMNIROUTE ----------
Head "OMNIROUTE"
$l = Get-NetTCPConnection -State Listen -LocalPort 20128 | Select-Object -First 1
if ($l) {
  Say OK "port 20128 listening on $($l.LocalAddress) (PID $($l.OwningProcess), $((Get-Process -Id $l.OwningProcess).ProcessName))"
  if ($l.LocalAddress -eq "0.0.0.0" -or $l.LocalAddress -eq "::") { Say WARN "bound to ALL interfaces (reachable from internet unless firewalled)" }
} else { Say FAIL "nothing listens on 20128" }
$t = Get-ScheduledTask -TaskName OmniRoute
if ($t) {
  $boot = ($t.Triggers | Where-Object { $_.CimClass.CimClassName -match 'Boot' }).Count
  "task OmniRoute: state=$($t.State), boot trigger=$([bool]$boot)"
  if (-not $boot) { Say WARN "OmniRoute task has no At-startup trigger" }
} else { Say WARN "scheduled task OmniRoute not found" }
$code = Http "http://127.0.0.1:20128/v1/models"
if ($code -eq "401" -or $code -eq "200") { Say OK "local /v1/models without key -> $code (service answers)" } else { Say FAIL "local /v1/models -> $code" }

# ---------- 4. CLOUDFLARED ----------
Head "CLOUDFLARED"
$cfp = @(Get-Process cloudflared)
if ($cfp.Count -eq 1) { Say OK "1 cloudflared process (PID $($cfp[0].Id), started $($cfp[0].StartTime))" }
elseif ($cfp.Count -eq 0) { Say FAIL "cloudflared is not running" }
else { Say WARN "$($cfp.Count) cloudflared processes (expected 1)" }
$ct = Get-ScheduledTask -TaskName Cloudflared-Tunnel
if ($ct) { "task Cloudflared-Tunnel: state=$($ct.State)" } else { Say WARN "task Cloudflared-Tunnel not found (no autostart after reboot)" }
$cf = "C:\apps\tools\cloudflared\cloudflared.exe"
$tl = & $cf tunnel list 2>&1 | Select-String 'oauth-watcher'
if ($tl) { "tunnel list: $($tl.Line.Trim())" }
$code = Http "https://$Domain/v1/models"
if ($code -eq "401" -or $code -eq "200") { Say OK "https://$Domain/v1/models -> $code (tunnel reaches OmniRoute)" }
elseif ($code -eq "502" -or $code -eq "530") { Say FAIL "https://$Domain -> $code (tunnel or OmniRoute down)" }
else { Say FAIL "https://$Domain -> $code" }

# ---------- 5. BOT ----------
Head "BOT"
if (-not (Test-Path $envf)) { Say FAIL ".env not found at $envf" }
$procs = Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' }
$run   = @($procs | Where-Object { $_.CommandLine -match 'run\.py' })
$oauth = @($procs | Where-Object { $_.CommandLine -match 'oauth_server\.py' })
if ($run.Count -ge 1)   { Say OK "run.py running, started $($run[0].CreationDate)" } else { Say FAIL "run.py is NOT running" }
if ($oauth.Count -ge 1) { Say OK "oauth_server.py running, started $($oauth[0].CreationDate)" } else { Say WARN "oauth_server.py is not running" }
if (Get-NetTCPConnection -State Listen -LocalPort 43127) { Say OK "port 43127 (oauth) listening" } else { Say WARN "port 43127 not listening" }

$base  = EnvVal "AI_BASE_URL"
$key   = EnvVal "AI_API_KEY"
$model = EnvVal "AI_MODEL"
"AI_FILTER_ENABLED=$(EnvVal 'AI_FILTER_ENABLED')  AI_BASE_URL=$base  AI_MODEL=$model  AI_API_KEY length=$($key.Length)"
if ($base -notmatch '127\.0\.0\.1|localhost') { Say WARN "AI_BASE_URL is not loopback - bot goes through network, key may travel over HTTP" }
if ($base -and $key) {
  $code = Http "$base/models" $key
  if ($code -eq "200") { Say OK "AI_BASE_URL/models with bot key -> 200" }
  elseif ($code -eq "401") { Say FAIL "bot key rejected by OmniRoute (401) - AI filter is broken" }
  else { Say FAIL "AI_BASE_URL/models -> $code" }
  if ($ChatTest) {
    $tmp = Join-Path $env:TEMP "chat_body.json"
    $body = '{"model":"' + $model + '","messages":[{"role":"user","content":"Reply with the single word OK"}],"max_tokens":8}'
    [System.IO.File]::WriteAllText($tmp, $body, (New-Object System.Text.UTF8Encoding($false)))
    $out = Join-Path $env:TEMP "chat_out.json"
    $cc = & curl.exe -s -m 60 -o $out -w "%{http_code}" -H "Authorization: Bearer $key" -H "Content-Type: application/json" --data-binary "@$tmp" "$base/chat/completions"
    if ($cc -eq "200") { Say OK "chat completion (model=$model) -> 200" } else { Say FAIL "chat completion -> $cc : $((Get-Content $out -Raw) -replace $key,'***')" }
    Remove-Item $tmp,$out -Force
  } else { "(chat completion test skipped, add -ChatTest)" }
}

$log = Join-Path $Bot "run.log"
if (Test-Path $log) {
  $age = [int]((Get-Date) - (Get-Item $log).LastWriteTime).TotalMinutes
  if ($age -gt 30) { Say WARN "run.log last written $age min ago (bot silent?)" } else { Say OK "run.log last written $age min ago" }
  $recent = Get-Content $log -Tail 400 | Where-Object { $_ -match 'ERROR|Traceback|AUTH_002|Connection refused|timed out' }
  if ($recent.Count -gt 0) { Say WARN "$($recent.Count) error-like lines in last 400 log lines; last 5:"; $recent | Select-Object -Last 5 | ForEach-Object { "        " + $_.Substring(0,[math]::Min(200,$_.Length)) } }
  else { Say OK "no error-like lines in last 400 log lines" }
} else { Say WARN "run.log not found" }

# ---------- 6. MAC PROXY TUNNEL ----------
Head "MAC HOME PROXY (reverse tunnel)"
if (Get-NetTCPConnection -State Listen -LocalPort 18080) {
  $ip = & curl.exe -s -m 12 -x http://127.0.0.1:18080 https://api.ipify.org
  if ($ip) { Say OK "127.0.0.1:18080 listening, exit IP via Mac = $ip" } else { Say WARN "18080 listening, but proxy request failed (is gost/ssh up on the Mac?)" }
} else { Say WARN "18080 not listening (Mac tunnel is down; bot uses manual proxy pool)" }

# ---------- 7. OPENROUTER (fallback) ----------
Head "OPENROUTER"
$pub = Http "https://openrouter.ai/api/v1/models"
if ($pub -eq "200") { Say OK "openrouter.ai reachable -> 200" } else { Say FAIL "openrouter.ai -> $pub" }
$orKey = EnvVal "OPENROUTER_API_KEY"
if ($orKey) {
  $k = Http "https://openrouter.ai/api/v1/auth/key" $orKey
  if ($k -eq "200") { Say OK "OPENROUTER_API_KEY valid" } else { Say FAIL "OPENROUTER_API_KEY check -> $k" }
} else { Say WARN "OPENROUTER_API_KEY not found in .env (no working fallback key)" }
"OPENROUTER_MODELS=$(EnvVal 'OPENROUTER_MODELS')"

# ---------- SUMMARY ----------
""
"== SUMMARY: $script:fail FAIL, $script:warn WARN =="
