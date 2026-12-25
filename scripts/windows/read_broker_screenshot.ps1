[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [Alias("Path")]
    [string]$ImagePath,
    [string]$Language = "zh-Hans-CN"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Wait-BrokerOcrOperation {
    param($Operation, [Type]$ResultType)
    $task = $script:AsTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    return $task.GetAwaiter().GetResult()
}

function Read-BrokerOcrLines {
    param([string]$FileName)
    if ($PSVersionTable.PSEdition -ne "Desktop") {
        throw "请使用 Windows PowerShell 5.1（powershell.exe）运行本脚本。"
    }
    try {
        Add-Type -AssemblyName System.Runtime.WindowsRuntime
        $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
        $null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
        $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
        $null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType = WindowsRuntime]
        $script:AsTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
            Where-Object { $_.Name -eq "AsTask" -and $_.IsGenericMethod -and
                $_.GetParameters().Count -eq 1 -and
                $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } |
            Select-Object -First 1
        $recognizers = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    } catch {
        throw "本机 Windows OCR 不可用，请检查 Windows 运行时和语言选项中的光学字符识别组件。"
    }
    $lang = $recognizers | Where-Object { $_.LanguageTag -eq $Language } | Select-Object -First 1
    if (-not $lang) {
        throw "没有指定的 Windows OCR 语言。请安装对应语言的光学字符识别组件，或用 -Language 选择已有语言。"
    }
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    if (-not $engine) { throw "Windows OCR 引擎初始化失败，请检查语言组件。" }
    $file = $stream = $bitmap = $null
    try {
        $file = [System.IO.File]::OpenRead($FileName)
        $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($file)
        $decoder = Wait-BrokerOcrOperation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $max = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
        if ($decoder.PixelWidth -gt $max -or $decoder.PixelHeight -gt $max) {
            throw "图片长边超过本机 OCR 限制（$max 像素），请分段截图并保留字段标签。"
        }
        $bitmap = Wait-BrokerOcrOperation ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Wait-BrokerOcrOperation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        foreach ($line in $result.Lines) { $line.Text }
    } finally {
        if ($bitmap) { $bitmap.Dispose() }
        if ($stream) { $stream.Dispose() }
        if ($file) { $file.Dispose() }
    }
}

function ConvertTo-BrokerOcrDraft {
    param([string[]]$Lines)
    # 只匹配一行中同时出现的单个标签和金额，保留原文，不将相邻列自行配对。
    $labels = [ordered]@{
        net_assets = "[净凈淨]资产|资产[净凈淨]值"
        available_cash = "可用资金|可用现金|资金可用"
        frozen_cash = "冻结资金|冻结现金|资金冻结"
        market_value = "股票总市值|股票市值|证券市值|总市值"
        financing = "融资余额|融资负债"
    }
    $candidates = [ordered]@{}
    foreach ($key in $labels.Keys) { $candidates[$key] = @() }
    $timeLines = @()
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        $line = $Lines[$i].Normalize([Text.NormalizationForm]::FormKC).Trim()
        if ($line -match '[0-9]\s*:\s*[0-9]|[0-9]\s*年|[0-9]{4}[-/]') {
            $timeLines += ($i + 1)
        }
        # 中文 OCR 会在汉字之间插空格。两个数字间的空格不能安全拼接。
        if ($line -match '[0-9]\s+[0-9]') { continue }
        $line = $line -replace '\s+', ''
        foreach ($key in $labels.Keys) {
            $pattern = '^(' + $labels[$key] + ')(?:\(元\))?[:=·]?(?:¥|CNY)?([+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)元?$'
            if ($line -match $pattern) {
                $candidates[$key] += [ordered]@{
                    line = $i + 1
                    label = $Matches[1]
                    amount = $Matches[2].Replace(",", "")
                }
            }
        }
    }
    $uncertain = @($labels.Keys | Where-Object { $candidates[$_].Count -ne 1 })
    return [ordered]@{
        status = "draft"
        verified = $false
        as_of = $null
        time_lines = $timeLines
        raw_lines = $Lines
        candidates = $candidates
        missing_or_ambiguous = $uncertain
        notice = "所有金额均需逐项对照原图。时间行仅供查找，请核实券商时点与币种。草稿不可直接入账。"
    }
}

try {
    $local = [IO.Path]::GetFullPath($ImagePath)
    if ($local -notmatch '^[a-z]:\\' -or $local.Substring(2).Contains(':') -or
        [IO.DriveInfo]::new($local.Substring(0, 3)).DriveType -ne [IO.DriveType]::Fixed) {
        throw "请指定本机磁盘上的单张截图。"
    }
    $item = Get-Item -LiteralPath $local
    if ($item.PSIsContainer -or $item.Extension -notin ".png", ".jpg", ".jpeg", ".bmp") {
        throw "只支持本机 PNG、JPEG 或 BMP 截图。"
    }
    $part = $item
    while ($null -ne $part) {
        if ($part.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "请使用本机原始截图，勿使用符号链接或云端占位文件。"
        }
        if ($part -is [IO.FileInfo]) { $part = $part.Directory } else { $part = $part.Parent }
    }
    $lines = @(Read-BrokerOcrLines $item.FullName)
    if (-not $lines.Count) { throw "未识别到文字，请核对截图清晰度和 OCR 语言。" }
    ConvertTo-BrokerOcrDraft -Lines $lines | ConvertTo-Json -Depth 6
} catch {
    $message = if ($_.Exception -is [System.Management.Automation.RuntimeException] -and
                   $_.Exception.Message -match '^(请|本机|没有|图片|未识别|只支持|Windows OCR)') {
        $_.Exception.Message
    } else { "无法读取或识别本机截图，请检查路径、图片格式及 Windows OCR 语言组件。" }
    [ordered]@{status = "error"; verified = $false; error = $message} | ConvertTo-Json
    exit 1
}
