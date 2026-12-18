# Local OCR only. Read one binary image from stdin, return UTF-8 JSON.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1

function Wait-OcrOperation($operation, [type]$resultType) {
    $task = $asTask.MakeGenericMethod($resultType).Invoke($null, @($operation))
    return $task.GetAwaiter().GetResult()
}

$memory = [IO.MemoryStream]::new()
[Console]::OpenStandardInput().CopyTo($memory)
$memory.Position = 0
$stream = [IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($memory)
$decoder = Wait-OcrOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$width = $decoder.PixelWidth
$height = $decoder.PixelHeight
$pixels = [long]$width * $height
if ($pixels -gt 12000000 -or [Math]::Max($width, $height) -gt [Windows.Media.Ocr.OcrEngine]::MaxImageDimension) {
    return '{"status":"too_large"}'
}
if ($width -lt 160 -and $height -lt 100) { return '{"status":"small"}' }

# Enlarge small UI text before OCR within the same pixel budget.
$transform = [Windows.Graphics.Imaging.BitmapTransform]::new()
if ($pixels -le 3000000 -and [Math]::Max($width, $height) -le 5000) {
    $transform.ScaledWidth = 2 * $width
    $transform.ScaledHeight = 2 * $height
}
$operation = $decoder.GetSoftwareBitmapAsync(
    [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
    [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied,
    $transform, [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation,
    [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)
$bitmap = Wait-OcrOperation $operation ([Windows.Graphics.Imaging.SoftwareBitmap])
$texts = [ordered]@{}
foreach ($tag in 'ru', 'en-US') {
    $language = [Windows.Globalization.Language]::new($tag)
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
    if ($null -eq $engine) { continue }
    $result = Wait-OcrOperation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $texts[$tag] = $result.Lines.Text -join "`n"
}
if ($texts.Count -eq 0) { return '{"status":"no_language"}' }
@{status='ok'; texts=$texts} | ConvertTo-Json -Compress
