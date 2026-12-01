# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 usbtrellis contributors
# Helper actions for run-tests.cmd (Windows PowerShell 5.1, no modules beyond the ones Windows ships).
# run-tests.cmd runs this file as a script block, so the PC's execution policy does not apply:
#     powershell -NoProfile -Command "& ([scriptblock]::Create([IO.File]::ReadAllText($env:KIT_PS))) <action>"
# Inputs come from environment variables set by run-tests.cmd; nothing here changes the PC or the phone (the
# programs it starts may, and run-tests.cmd asks the user first).
#   step            run STEP_EXE (or kit:sysinfo) with STEP_ARGS in STEP_CWD, stdout to STEP_OUT, kill after STEP_TIMEOUT seconds,
#                   append one line to KIT_SUMMARY; exit codes listed in STEP_OK_CODES (default "0") count as OK
#   sysinfo         print Windows version, the state of Apple's software and related processes (read-only queries)
#   usb-check       read the usb_activate --list output in CHECK_IN, write CHECK_CMD (USB_PHONES), add summary lines
#   usb-result      read a usb_activate --enable/--disable output in CHECK_IN, add a summary line (CHECK_LABEL)
#   capture-mode    read the console transcript in CHECK_IN (capture-mode.txt: Apple listing, usb.list, 3 s relay), add summary lines
#   restore-wait    read the console transcript in CHECK_IN (after-restore.txt), add a summary line
#   discover        read the console transcript in CHECK_IN (devices.list), write CHECK_CMD, add summary lines
#   session         read the console transcript in CHECK_IN (session run), add summary lines, explain the outcome
#   zip             zip KIT_RES into KIT_RES.zip

$ErrorActionPreference = 'Continue'
$action = $args[0]

function Add-Summary([string]$text) {
    [IO.File]::AppendAllText($env:KIT_SUMMARY, $text + "`r`n")
}

function Write-Cmd([string[]]$lines) {
    [IO.File]::WriteAllLines($env:CHECK_CMD, $lines, [Text.Encoding]::ASCII)
}

function Read-Messages([string]$path) {
    # Console transcript lines look like "    1234 {json}"; returns the parsed JSON objects in order.
    $list = New-Object System.Collections.ArrayList
    if (-not (Test-Path -LiteralPath $path)) { return ,$list }
    foreach ($line in [IO.File]::ReadAllLines($path, [Text.Encoding]::UTF8)) {
        if ($line -match '^\s*\d+\s+(\{.*\})\s*$') {
            try { [void]$list.Add(($Matches[1] | ConvertFrom-Json)) } catch { }
        }
    }
    return ,$list
}

function Last-Response($msgs, [string]$id) {
    return $msgs | Where-Object { $_.re -eq $id -and $null -ne $_.ok } | Select-Object -Last 1
}

function Apple-Listing($r, [string]$label) {
    if (-not $r) { return "${label}: unknown (no devices.list answer)" }
    if (-not $r.ok) { return "${label}: unknown (devices.list failed: $($r.error.code))" }
    $errs = @($r.result.errors | ForEach-Object { $_.code }) -join ', '
    if ($r.result.found) { return "${label}: yes, after $($r.result.waited_ms) ms ($(@($r.result.devices).Count) device(s))" }
    return "${label}: NO (waited $($r.result.waited_ms) ms$(if ($errs) { '; errors: ' + $errs }))"
}

function Hex2($v) { if ($null -eq $v) { return '?' } return ('0x{0:X2}' -f [int]$v) }

function Section([string]$title, [scriptblock]$body) {
    "`r`n== $title"
    try { & $body | Out-String -Width 400 } catch { "  (query failed: $($_.Exception.Message))" }
}

function Add-StepLine([string]$name, [string]$result, $code, [double]$seconds, [string]$out) {
    $line = '{0,-42} {1,-8} exit={2,-5} {3,6:N1} s  {4}' -f $name, $result, $code, $seconds, (Split-Path $out -Leaf)
    Add-Summary $line
    Write-Host "  $line"
}

function Invoke-Step {
    $name = $env:STEP_NAME; $out = $env:STEP_OUT; $limit = [int]$env:STEP_TIMEOUT
    $err = $out -replace '\.txt$', '.stderr.txt'
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $result = 'FAILED'; $code = '-'
    Write-Host ("  running: {0} (at most {1} s)" -f $name, $limit)
    try {
        $exe = $env:STEP_EXE; $argv = $env:STEP_ARGS
        if ($exe -eq 'kit:sysinfo') {  # this file's sysinfo action in a child PowerShell, so it is time-limited too
            $exe = Join-Path $PSHOME 'powershell.exe'
            $argv = '-NoProfile -NonInteractive -Command "& ([scriptblock]::Create([IO.File]::ReadAllText($env:KIT_PS))) sysinfo"'
        }
        $sp = @{ FilePath = $exe; WorkingDirectory = $env:STEP_CWD; NoNewWindow = $true; PassThru = $true
                 RedirectStandardOutput = $out; RedirectStandardError = $err }
        if ($argv) { $sp.ArgumentList = $argv }
        $p = Start-Process @sp
        $null = $p.Handle  # keeps the exit code readable after the process ends
        if ($p.WaitForExit($limit * 1000)) {
            $p.WaitForExit()
            $code = $p.ExitCode
            $okCodes = if ($env:STEP_OK_CODES) { @($env:STEP_OK_CODES -split ' ' | Where-Object { $_ }) } else { @('0') }
            $result = if ($okCodes -contains [string]$code) { 'OK' } else { 'FAILED' }
        } else {
            & taskkill.exe /T /F /PID $p.Id 2>&1 | Out-Null
            [void]$p.WaitForExit(5000)
            $result = 'TIMEOUT'
            [IO.File]::AppendAllText($out, "`r`n[kit] stopped after $limit s (time limit)`r`n")
        }
    } catch {
        $result = 'NOT-RUN'
        [IO.File]::AppendAllText($err, "[kit] could not start: $($_.Exception.Message)`r`n")
    }
    if ((Test-Path -LiteralPath $err) -and (Get-Item -LiteralPath $err).Length -eq 0) { Remove-Item -LiteralPath $err }
    Add-StepLine $name $result $code $sw.Elapsed.TotalSeconds $out
}

switch ($action) {

'step' { Invoke-Step }

'sysinfo' {
    "usbtrellis test kit system report, $(Get-Date -Format o)"
    Section 'Windows' {
        Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' |
            Select-Object ProductName, DisplayVersion, EditionID, CurrentBuild, UBR | Format-List
        Get-CimInstance Win32_OperatingSystem | Select-Object Caption, Version, BuildNumber, OSArchitecture | Format-List
        "PowerShell $($PSVersionTable.PSVersion)"
        $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator)
        "Running as administrator: $admin"
    }
    Section 'Apple apps from the Microsoft Store (Get-AppxPackage, current user)' {
        $a = Get-AppxPackage -Name '*Apple*'
        if ($a) { $a | Select-Object Name, Version, Status | Format-Table -AutoSize } else { 'none (no Apple Devices / iTunes Store app)' }
    }
    Section 'Apple desktop programs (installed programs list)' {
        $keys = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
                'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
                'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
        $r = Get-ItemProperty $keys -ErrorAction SilentlyContinue |
            Where-Object { $_.DisplayName -match 'Apple|iTunes|Bonjour|iCloud' } |
            Select-Object DisplayName, DisplayVersion, Publisher
        if ($r) { $r | Sort-Object DisplayName | Format-Table -AutoSize } else { 'none (no iTunes from apple.com, no Apple Mobile Device Support)' }
    }
    Section 'Apple / Bonjour services' {
        $s = Get-Service | Where-Object { $_.Name -match 'Apple|Bonjour|mDNS' -or $_.DisplayName -match 'Apple|Bonjour|iPod' }
        if ($s) { $s | Select-Object Name, DisplayName, Status, StartType | Format-Table -AutoSize } else { 'none' }
    }
    Section 'Processes whose name contains apple, itunes, iphone, usbtrellis, mirror, usbmux, mdns or python' {
        $p = Get-CimInstance Win32_Process -ErrorAction Stop |
            Where-Object { $_.Name -match 'apple|itunes|iphone|usbtrellis|mirror|usbmux|mdns|python' }
        if ($p) {
            $p | Sort-Object Name | Select-Object Name, @{ n = 'PID'; e = { $_.ProcessId } },
                @{ n = 'Path'; e = { if ($_.ExecutablePath) { $_.ExecutablePath } else { '(not readable without administrator rights)' } } } |
                Format-Table -AutoSize -Wrap
        } else { 'none' }
    }
    Section 'sc query "Apple Mobile Device Service"' { & sc.exe query "Apple Mobile Device Service"; & sc.exe qc "Apple Mobile Device Service" }
    Section 'Apple USB devices present (VID 05AC) and their drivers' {
        $d = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object { $_.InstanceId -match 'VID_05AC' }
        if (-not $d) { 'none' } else {
            foreach ($x in $d) {
                $inf = (Get-PnpDeviceProperty -InstanceId $x.InstanceId -KeyName DEVPKEY_Device_DriverInfPath -ErrorAction SilentlyContinue).Data
                $svc = (Get-PnpDeviceProperty -InstanceId $x.InstanceId -KeyName DEVPKEY_Device_Service -ErrorAction SilentlyContinue).Data
                $pc = (Get-PnpDeviceProperty -InstanceId $x.InstanceId -KeyName DEVPKEY_Device_ProblemCode -ErrorAction SilentlyContinue).Data
                [pscustomobject]@{ Status = $x.Status; Class = $x.Class; Name = $x.FriendlyName; Service = $svc; Inf = $inf
                                   Problem = $pc; InstanceId = $x.InstanceId }
            }
        }
    }
    Section 'Code integrity (Smart App Control, memory integrity)' {
        $ci = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -ErrorAction SilentlyContinue
        "Smart App Control state (0 off, 1 on, 2 evaluation): $($ci.VerifiedAndReputablePolicyState)"
        $h = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity' -ErrorAction SilentlyContinue
        "Memory integrity enabled: $($h.Enabled)"
    }
}

'usb-check' {
    $text = if (Test-Path -LiteralPath $env:CHECK_IN) { [IO.File]::ReadAllText($env:CHECK_IN) } else { '' }
    $phones = -1; $lines = @()
    if ($text -match 'libusb0\.dll (not found|could not be loaded)[^\r\n]*') {
        $lines += "  libusb0.dll did not load: $($Matches[0])"
    } elseif ($text -match 'Apple devices visible through libusb0: (\d+) \(phones: (\d+)\)') {
        $apple = [int]$Matches[1]; $phones = [int]$Matches[2]
        $total = if ($text -match 'devices visible through libusb0: (\d+)') { $Matches[1] } else { '?' }
        if ($phones -eq 0) {
            $lines += "  libusb-win32 filter not present on this PC: libusb0 sees no Apple phone ($apple Apple device(s), $total device(s) in total)"
        } else {
            $lines += "  libusb0: dll loaded, sees $phones Apple phone(s) ($total device(s) in total)"
            foreach ($m in [regex]::Matches($text, '(?m)^\s+(\S+\s+VID 05AC PID [0-9A-F]{4})[^\r\n]*phone=yes[^\r\n]*\r?\n\s+(current configuration: [^\r\n]*|usb_open failed[^\r\n]*)')) {
                $lines += "  phone $($m.Groups[1].Value -replace '\s+', ' '): $($m.Groups[2].Value)"
            }
        }
    } elseif ($text -match 'time limit[^\r\n]*') {
        $lines += "  usb_activate --list: $($Matches[0])"
    } else {
        $lines += '  usb_activate --list: no answer (see 1a-usb-list.txt)'
    }
    Write-Cmd @("set ""USB_PHONES=$phones""")
    foreach ($l in $lines) { Add-Summary $l; Write-Host $l }
}

'usb-result' {
    $text = if (Test-Path -LiteralPath $env:CHECK_IN) { [IO.File]::ReadAllText($env:CHECK_IN) } else { '' }
    $r = if ($text -match '(?m)^result: (-?\d+) after (\d+) ms') { "returned $($Matches[1]) after $($Matches[2]) ms" }
         elseif ($text -match 'Nothing was sent[^\r\n]*|nothing was sent[^\r\n]*') { 'not sent' }
         elseif ($text -match 'time limit[^\r\n]*') { $Matches[0] }
         else { 'no answer' }
    $l = "  ${env:CHECK_LABEL}: $r"
    Add-Summary $l; Write-Host $l
}

'capture-mode' {
    $msgs = Read-Messages $env:CHECK_IN
    $lines = @()
    $lines += '  ' + (Apple-Listing (Last-Response $msgs 'apple') "capture mode: Apple's service lists the phone")
    $u = Last-Response $msgs 'usb'
    if (-not $u) { $lines += '  capture mode: usb.list gave no answer' }
    elseif (-not $u.ok) { $lines += "  capture mode: usb.list failed: $($u.error.code) - $($u.error.message)" }
    else {
        $phones = @($u.result.devices | Where-Object { $_.phone })
        if ($phones.Count -eq 0) { $lines += '  capture mode: libusb0 sees no phone' }
        foreach ($d in $phones) {
            $t = "  capture mode: libusb0 sees PID $('{0:X4}' -f [int]$d.pid), configuration $($d.configuration) of $($d.configurations), serial read: $(if ($d.serial) { 'yes' } else { 'no' }), descriptors readable: $($d.descriptors)"
            if ($d.interface) {
                $i = $d.interface
                $t += "; capture interface $($i.interface) (IN $(Hex2 $i.ep_in), OUT $(Hex2 $i.ep_out), max packet $($i.max_packet_in))"
            } else { $t += '; NO capture interface (class FF/2A/FF) in that configuration' }
            $lines += $t
        }
    }
    $first = $msgs | Where-Object { $_.re -eq 'relay' -and $_.progress -and $null -ne $_.progress.relay } | Select-Object -First 1
    $final = Last-Response $msgs 'relay'
    if ($first) {
        $p = $first.progress
        $notes = @($p.notes.PSObject.Properties | ForEach-Object { "$($_.Name)=$(@($_.Value) -join '/')" }) -join ', '
        $lines += "  relay: opened interface $($p.interface) (IN $(Hex2 $p.ep_in), OUT $(Hex2 $p.ep_out))$(if ($notes) { '; ' + $notes })"
    } elseif ($final -and -not $final.ok) {
        $det = if ($final.error.details) { ($final.error.details | ConvertTo-Json -Compress -Depth 4) } else { '' }
        $lines += "  relay: could not open: $($final.error.code) - $($final.error.message) $det"
    } else { $lines += '  relay: no answer' }
    $stats = if ($final -and $final.ok) { $final.result } elseif ($final -and $final.error.details) { $final.error.details.stats } else { $null }
    if ($first -and $stats) {
        if ([long]$stats.'in'.bytes -gt 0) {
            $pk = @($stats.first_in | Select-Object -First 4 | ForEach-Object { "$($_.len) bytes at $($_.t_ms) ms: $($_.hex)" }) -join '; '
            $lines += "  relay: the phone sent $($stats.'in'.bytes) bytes in $($stats.'in'.transfers) transfers within $($stats.uptime_ms) ms; first: $pk"
        } else {
            $lines += "  relay: the phone sent NOTHING in $($stats.uptime_ms) ms (no bulk IN data; zero-length transfers: $($stats.'in'.zero_length))"
        }
        $lines += "  relay: ended $(if ($final.ok) { 'normally (' + $final.result.reason + ')' } else { 'with ' + $final.error.code + ' - ' + $final.error.message })"
    } elseif ($first) { $lines += '  relay: no final answer (see 1b1-capture-mode.txt)' }
    foreach ($l in $lines) { Add-Summary $l; Write-Host $l }
}

'restore-wait' {
    $msgs = Read-Messages $env:CHECK_IN
    $l = '  ' + (Apple-Listing (Last-Response $msgs 'apple') "after restore: Apple's service lists the phone again")
    Add-Summary $l; Write-Host $l
}

'discover' {
    $msgs = Read-Messages $env:CHECK_IN
    $hello = $msgs | Where-Object { $_.ev -eq 'hello' } | Select-Object -First 1
    $resp = $msgs | Where-Object { $_.re -eq 'devs' } | Select-Object -Last 1
    $verdict = 'error'; $udid = ''; $text = ''
    if ($hello) { Add-Summary ("  helper {0} started in {1} mode" -f $hello.data.helper_version, $hello.data.mode) }
    if (-not $resp) {
        $text = 'PHONE: unknown (the helper gave no devices.list answer; see 2a-discovery.txt)'
    } elseif (-not $resp.ok) {
        $text = "PHONE: unknown (devices.list failed: $($resp.error.code))"
    } else {
        $devs = @($resp.result.devices)
        $errs = @($resp.result.errors | ForEach-Object { $_.code }) -join ', '
        if ($devs.Count -eq 0) {
            $verdict = 'none'
            $why = if ($errs -match 'usbmux_unavailable') { "Apple Mobile Device service not reachable ($errs)" }
                   elseif ($errs) { $errs } else { 'Apple''s service sees no phone' }
            $text = "PHONE: none ($why)"
        } else {
            $usb = @($devs | Where-Object { $_.connections -contains 'usb' })
            $d = if ($usb.Count) { $usb[0] } else { $devs[0] }
            $udid = [string]$d.udid
            $ios = [string]$d.ios_version
            $text = "PHONE: found $($devs.Count); using $($d.model) iOS $ios, trusted=$($d.trusted), developer_mode=$($d.developer_mode)"
            if ($d.error) { $text += ", error=$($d.error)" }
            $text += if ($d.locked) { ', locked=yes' } else { ', locked=not reported' }
            $verdict = 'ok'
            if ($udid -notmatch '^[0-9A-Fa-f-]{20,40}$') { $verdict = 'error'; $text += ' (unexpected id format)' }
            elseif ($ios -match '^(\d+)\.(\d+)' -and ([int]$Matches[1] * 100 + [int]$Matches[2]) -lt 1704) { $verdict = 'old_ios' }
            elseif ($d.developer_mode -eq 'off') { $verdict = 'devmode_off' }
        }
    }
    Add-Summary "  $text"
    Write-Host "  $text"
    Write-Cmd @("set ""DISC_VERDICT=$verdict""", "set ""DISC_UDID=$udid""")
}

'session' {
    $msgs = Read-Messages $env:CHECK_IN
    # The final stopped/closed state is the console quitting, not an outcome.
    $states = @($msgs | Where-Object { $_.ev -eq 'state' } | ForEach-Object { $_.data } |
                Where-Object { -not ($_.state -eq 'stopped' -and $_.reason -eq 'closed') })
    $ready = @($states | Where-Object { $_.state -eq 'ready' })
    $reasons = @($states | Where-Object { $_.reason } | ForEach-Object { $_.reason } | Select-Object -Unique)
    $last = if ($states.Count) { $states[-1] } else { $null }
    $raw = if (Test-Path -LiteralPath $env:CHECK_IN) { [IO.File]::ReadAllText($env:CHECK_IN) } else { '' }
    $lines = @()
    $lines += "  session: ready reached: $(if ($ready.Count) { 'yes, epoch ' + $ready[0].epoch } else { 'no' }); " +
              "last state: $(if ($last) { $last.state } else { 'none' }); reasons seen: $(if ($reasons.Count) { $reasons -join ', ' } else { '-' })"
    foreach ($id in 'ddi', 'info', 'display', 'status2') {
        $r = $msgs | Where-Object { $_.re -eq $id -and $null -ne $_.ok } | Select-Object -Last 1
        if ($id -eq 'status2' -and -not $r) { continue }
        $label = @{ ddi = 'ddi.status'; info = 'device.info'; display = 'display.info'; status2 = 'session.status after home press' }[$id]
        $v = if (-not $r) { 'no answer' } elseif ($r.ok) { 'ok' } else { "error $($r.error.code)" }
        if ($id -eq 'ddi' -and $r -and $r.ok) { $v += " (mounted=$($r.result.mounted), developer_mode=$($r.result.developer_mode))" }
        $lines += "  ${label}: $v"
    }
    $rej = @($msgs | Where-Object { $_.ev -eq 'input_rejected' })
    $failed = @($msgs | Where-Object { $_.ev -eq 'input_failed' })
    if ($raw -match '"button":"home"') {
        $lines += "  home press: sent, rejected: $(if ($rej.Count) { 'yes' } else { 'no' }), failed events: $($failed.Count)"
        # Input counters in session.status (PROTOCOL.md "Input counters"): compare before (status) and after (status2).
        $s1 = $msgs | Where-Object { $_.re -eq 'status' -and $_.ok } | Select-Object -Last 1
        $s2 = $msgs | Where-Object { $_.re -eq 'status2' -and $_.ok } | Select-Object -Last 1
        $b2 = if ($s2) { $s2.result.input.ops.button } else { $null }
        if (-not $s2) {
            $lines += '  home press confirmed by the helper: unknown (no session.status answer after the press)'
        } elseif (-not $b2) {
            $lines += '  home press confirmed by the helper: unknown (this helper reports no input counters)'
        } else {
            $b1 = if ($s1 -and $s1.result.input.ops) { $s1.result.input.ops.button } else { $null }
            $acc = [int]$b2.accepted - $(if ($b1) { [int]$b1.accepted } else { 0 })
            $app = [int]$b2.applied - $(if ($b1) { [int]$b1.applied } else { 0 })
            $fail = [int]$b2.failed - $(if ($b1) { [int]$b1.failed } else { 0 })
            $ok = if ($acc -ge 1 -and $app -ge 1 -and $fail -eq 0) { 'yes' } else { 'NO' }
            $lines += "  home press confirmed by the helper: $ok (button actions accepted $acc, applied $app, failed $fail; " +
                      "button reports sent $($s2.result.input.reports.button))"
        }
        foreach ($f in $failed) { $lines += "  input failed: $($f.data.op) $($f.data.code) x$($f.data.count): $($f.data.message)" }
    }
    $help = @()
    if ($raw -match 'device\.unsupported_os') { $help += 'The phone''s iOS is older than 17.4, which the helper does not support.' }
    if ($reasons -contains 'devmode_off') { $help += 'Developer Mode is off: Settings > Privacy & Security > Developer Mode > on, restart the phone.' }
    if ($reasons -contains 'ddi_required') { $help += 'The phone needs the developer disk image, which this kit cannot supply (DEVICE_TEST_CHECKLIST.md, A6). The answers above are still useful.' }
    if ($reasons -contains 'trust') { $help += 'Tap Trust on the phone, enter the passcode, then run the kit again.' }
    if ($reasons -contains 'unlock') { $help += 'Unlock the phone, then run the kit again.' }
    foreach ($l in $lines) { Add-Summary $l; Write-Host $l }
    foreach ($h in $help) { Add-Summary "  note: $h"; Write-Host "  note: $h" }
}

'zip' {
    $res = $env:KIT_RES
    $zip = "$res.zip"
    if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
    try {
        Compress-Archive -Path (Join-Path $res '*') -DestinationPath $zip -ErrorAction Stop
    } catch {
        Write-Host "  Compress-Archive failed ($($_.Exception.Message)), trying tar"
        & tar.exe -a -c -f $zip -C $res . 2>&1 | Out-Host
    }
    if (Test-Path -LiteralPath $zip) { exit 0 } else { exit 1 }
}

default { Write-Host "kit.ps1: unknown action '$action'"; exit 2 }
}
