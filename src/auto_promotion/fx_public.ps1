# One public API request. No browser session, account credentials, or redirects.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
try {
    $req = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($req.route -cnotmatch '^(conversation|status)$' -or $req.id -cnotmatch '^[1-9][0-9]{14,19}$') { throw 'Invalid input' }
    $url = 'https://api.fxtwitter.com/2/' + $req.route + '/' + $req.id
    if ($req.route -eq 'conversation') {
        $url += '?ranking_mode=recency'
        if ($req.cursor) { $url += '&cursor=' + [Uri]::EscapeDataString($req.cursor) }
    }
    $opts = @{}
    $proxy = [Net.WebRequest]::GetSystemWebProxy().GetProxy([uri]$url)
    if ($proxy.IsLoopback -and !$proxy.UserInfo) { $opts.Proxy = $proxy.AbsoluteUri }
    $res = Invoke-WebRequest -Uri $url @opts -MaximumRedirection 0 -SkipHttpErrorCheck -TimeoutSec 12
    $status = [int]$res.StatusCode
    $wait = [string]($res.Headers['Retry-After'] -join '')
    if ($res.Headers['cf-mitigated']) { $status = 403 }
    $json = ($res.Headers['Content-Type'] -join '') -match '^application/json\b'
    $header = @{http=$status;retry=$wait;json=$json} | ConvertTo-Json -Compress
    [Console]::WriteLine($header)
    if ($json -and $res.RawContentLength -le 8388608) {
        [Console]::Write([string]$res.Content)
    }
} catch {
    [Console]::WriteLine('{"http":0,"json":false}')
}
