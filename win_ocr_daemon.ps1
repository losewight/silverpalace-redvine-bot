param([string]$Lang = 'zh-Hans-CN')
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
[Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] | Out-Null

$engines = @{}
foreach ($tag in @('zh-Hans-CN', 'en-US')) {
    $langObj = New-Object Windows.Globalization.Language($tag)
    $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
    if ($eng) { $engines[$tag] = $eng }
}
$defaultEng = $engines[$Lang]
if (-not $defaultEng) { $defaultEng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (-not $defaultEng) { throw "Cannot create OCR engine for $Lang" }

# Ready handshake
$loaded = ($engines.Keys -join ',')
[Console]::Out.WriteLine('{"ready":true,"langs":"' + $loaded + '"}')
[Console]::Out.Flush()

while ($null -ne ($rawLine = [Console]::In.ReadLine())) {
    $rawLine = $rawLine.Trim()
    if (-not $rawLine) { continue }
    if ($rawLine -eq '__QUIT__') { break }
    $eng = $defaultEng
    $path = $rawLine
    if ($rawLine.Contains('|')) {
        $parts = $rawLine.Split('|', 2)
        $reqLang = $parts[0]
        $path = $parts[1]
        if ($reqLang -eq 'en' -and $engines.ContainsKey('en-US')) { $eng = $engines['en-US'] }
        elseif ($reqLang -eq 'zh' -and $engines.ContainsKey('zh-Hans-CN')) { $eng = $engines['zh-Hans-CN'] }
        elseif ($engines.ContainsKey($reqLang)) { $eng = $engines[$reqLang] }
    }
    try {
        $fullPath = (Resolve-Path -LiteralPath $path).Path
        $bytes = [System.IO.File]::ReadAllBytes($fullPath)
        $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
        $writer = New-Object Windows.Storage.Streams.DataWriter($stream)
        $writer.WriteBytes($bytes)
        Await ($writer.StoreAsync()) ([uint32]) | Out-Null
        Await ($writer.FlushAsync()) ([bool]) | Out-Null
        $writer.DetachStream() | Out-Null
        $writer.Dispose()
        $stream.Seek(0)
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await ($eng.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $bitmap.Dispose()
        $stream.Dispose()
        $lines = @()
        foreach ($line in $result.Lines) {
            $xs = $line.Words | ForEach-Object { $_.BoundingRect.X }
            $ys = $line.Words | ForEach-Object { $_.BoundingRect.Y }
            $x2s = $line.Words | ForEach-Object { $_.BoundingRect.X + $_.BoundingRect.Width }
            $y2s = $line.Words | ForEach-Object { $_.BoundingRect.Y + $_.BoundingRect.Height }
            $lines += [PSCustomObject]@{
                text = $line.Text
                x0 = [int](($xs | Measure-Object -Minimum).Minimum)
                y0 = [int](($ys | Measure-Object -Minimum).Minimum)
                x1 = [int](($x2s | Measure-Object -Maximum).Maximum)
                y1 = [int](($y2s | Measure-Object -Maximum).Maximum)
            }
        }
        $resp = [PSCustomObject]@{ ok = $true; lines = $lines } | ConvertTo-Json -Compress -Depth 4
        [Console]::Out.WriteLine($resp)
    } catch {
        $msg = ($_.Exception.Message -replace '"', '\"' -replace "`r|`n", ' ')
        [Console]::Out.WriteLine('{"ok":false,"error":"' + $msg + '"}')
    }
    [Console]::Out.Flush()
}
