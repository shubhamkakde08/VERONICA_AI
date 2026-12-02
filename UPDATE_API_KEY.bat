@echo off
REM Puts a NEW Claude API key into this folder's .env (hidden typing, never shown or logged),
REM tests it with Anthropic, then restarts VERONICA. A backup of the old .env is kept as .env.bak_key
cd /d "%~dp0"
if not exist ".env" (echo .env not found in %CD% & pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
 "$s = Read-Host 'Paste the new Claude API key (sk-ant-...) and press Enter' -AsSecureString;" ^
 "$k = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)).Trim().Trim([char]34).Trim([char]39);" ^
 "if ($k -notmatch '^sk-ant-[A-Za-z0-9_\-]{20,}$') { Write-Host 'That does not look like a Claude key (it should start with sk-ant-). Nothing changed.' -F Red; exit 1 };" ^
 "try { Invoke-RestMethod 'https://api.anthropic.com/v1/models?limit=1' -Headers @{'x-api-key'=$k;'anthropic-version'='2023-06-01'} -TimeoutSec 20 | Out-Null; Write-Host 'Key works with Anthropic.' -F Green }" ^
 "catch { Write-Host ('Anthropic rejected this key: ' + $_.Exception.Message + '  Nothing changed.') -F Red; exit 1 };" ^
 "Copy-Item .env .env.bak_key -Force;" ^
 "$t = [IO.File]::ReadAllText((Resolve-Path .env));" ^
 "if ($t -match '(?m)^ANTHROPIC_API_KEY=.*$') { $t = [regex]::Replace($t, '(?m)^ANTHROPIC_API_KEY=.*$', 'ANTHROPIC_API_KEY=' + $k) } else { $t = $t.TrimEnd() + [Environment]::NewLine + 'ANTHROPIC_API_KEY=' + $k + [Environment]::NewLine };" ^
 "[IO.File]::WriteAllText((Resolve-Path .env), $t, (New-Object Text.UTF8Encoding $false));" ^
 "Write-Host 'New key saved in .env (old file kept as .env.bak_key).' -F Green"
if errorlevel 1 (echo. & pause & exit /b 1)
echo.
if exist RESTART_VERONICA.bat (
  echo Restarting VERONICA so it uses the new key...
  call RESTART_VERONICA.bat
) else (
  echo Now restart VERONICA ^(its scheduled task, or restart the PC^) so it uses the new key.
  pause
)
