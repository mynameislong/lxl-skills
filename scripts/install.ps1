param(
  [string]$Source = (Split-Path -Parent $PSScriptRoot),
  [ValidatePattern('\S')][string]$ClaudeDir,
  [ValidatePattern('\S')][string]$CodexDir,
  [ValidatePattern('\S')][string]$AntigravityDir,
  [switch]$Sync,
  [switch]$Doctor,
  [switch]$Validate,
  [switch]$DryRun,
  [switch]$Uninstall,
  [switch]$PruneBackups,
  [int]$Keep = 5,
  [switch]$VerboseBackups,
  [switch]$DevLink
)

$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false, $true)
$pathComparison = [StringComparison]::OrdinalIgnoreCase
if (@(@($Sync, $Doctor, $Validate, $Uninstall, $PruneBackups) | Where-Object { $_ }).Count -gt 1) {
  throw '请从 -Sync、-Doctor、-Validate、-Uninstall、-PruneBackups 中只选一项。'
}
if ($Keep -lt 1) {
  throw '-Keep 必须为大于等于 1 的整数。'
}

function Get-AbsolutePath([string]$Path) {
  $full = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
  if ($full -match '[\r\n]') { throw '目录路径不可包含换行。' }
  if ($full -eq [IO.Path]::GetPathRoot($full)) { return $full }
  $full.TrimEnd('\', '/')
}

function Get-ExistingItem([string]$Path) {
  try { Get-Item -LiteralPath $Path -Force -ErrorAction Stop }
  catch [System.Management.Automation.ItemNotFoundException] { }
}

function Assert-PlainDirectory([string]$Path) {
  # 安装和备份都在已确认的普通目录内。先检查父路径，避免联接把移动指向另一棵目录树。
  if ($Path -eq [IO.Path]::GetPathRoot($Path)) { return }
  Assert-PlainDirectory ([IO.Path]::GetDirectoryName($Path))
  $item = Get-ExistingItem $Path
  if ($item -and (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint))) {
    throw "路径必须是普通目录：$Path"
  }
}

function Resolve-SourceDirectory([string]$Path,
    [System.Collections.Generic.HashSet[string]]$ActiveLinks = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)) {
  # 仅归一化只读源码入口；安装目标、备份和包内路径继续使用普通目录检查。
  $full = Get-AbsolutePath $Path
  if ($full -eq [IO.Path]::GetPathRoot($full)) { return $full }
  $parent = Resolve-SourceDirectory ([IO.Path]::GetDirectoryName($full)) $ActiveLinks
  $candidate = Join-Path $parent ([IO.Path]::GetFileName($full))
  $item = Get-ExistingItem $candidate
  if (-not $item -or -not $item.PSIsContainer) { throw "源码目录不存在或不是目录：$candidate" }
  if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $candidate }
  $targets = @($item.Target)
  if ($item.LinkType -notin @('Junction', 'SymbolicLink') -or $targets.Count -ne 1 -or
      [string]::IsNullOrWhiteSpace([string]$targets[0])) {
    throw "不支持的源码目录重解析点：$candidate"
  }
  if ($ActiveLinks.Count -ge 32 -or -not $ActiveLinks.Add($candidate)) {
    throw "源码目录联接存在循环或链路过长：$candidate"
  }
  try {
    $target = [string]$targets[0]
    if (-not [IO.Path]::IsPathRooted($target)) { $target = Join-Path $parent $target }
    Resolve-SourceDirectory $target $ActiveLinks
  } finally {
    [void]$ActiveLinks.Remove($candidate)
  }
}

function Get-PackageFile([string]$Root, [string]$RelativePath) {
  $file = Join-Path $Root $RelativePath
  Assert-PlainDirectory (Split-Path -Parent $file)
  $item = Get-ExistingItem $file
  if (-not $item -or $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw "缺少普通文件：$file"
  }
  $item.FullName
}

function Get-BytesHash([byte[]]$Bytes) {
  $sha = [Security.Cryptography.SHA256]::Create()
  try { [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant() }
  finally { $sha.Dispose() }
}

$sourcePath = Resolve-SourceDirectory $Source
Assert-PlainDirectory $sourcePath
$package = @([IO.File]::ReadAllLines((Get-PackageFile $sourcePath 'scripts/package.txt'), $utf8) | Where-Object { $_ })
if ('SKILL.md' -cnotin $package -or 'agents/openai.yaml' -cnotin $package -or 'scripts/package.txt' -cnotin $package) {
  throw '安装清单缺少技能入口、Codex 配置或清单自身。'
}
$sourceHashes = @{}
foreach ($relative in $package) {
  if ($relative -cnotmatch '^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*(?:/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)*$' -or $sourceHashes.ContainsKey($relative)) {
    throw "安装清单中存在无效或重复的路径：$relative"
  }
  $file = Get-PackageFile $sourcePath $relative
  $sourceHashes[$relative] = Get-BytesHash ([IO.File]::ReadAllBytes($file))
}

$sourceText = [IO.File]::ReadAllText((Join-Path $sourcePath 'SKILL.md'), $utf8).Replace("`r`n", "`n")
$header = [regex]::Match($sourceText, '\A---[ \t]*\n(?<yaml>[\s\S]*?)^---[ \t]*(?=\n|\z)', [Text.RegularExpressions.RegexOptions]::Multiline)
if (-not $header.Success) { throw 'SKILL.md 缺少完整 YAML 头。' }
$yaml = $header.Groups['yaml'].Value
$names = [regex]::Matches($yaml, '(?m)^name:[ \t]*([a-z0-9]+(?:-[a-z0-9]+)*)[ \t]*$')
if ($names.Count -ne 1 -or $names[0].Groups[1].Length -gt 64 -or $yaml -cnotmatch '(?m)^description:[ \t]*\S' -or $yaml -cmatch '(?m)^disable-model-invocation:') {
  throw 'SKILL.md 需要合法的 name 和 description。Claude 专属调用设置由安装器添加。'
}
$skillName = $names[0].Groups[1].Value
$version = [regex]::Match($yaml, '(?m)^ +version: +"([0-9A-Za-z.-]+)" *$').Groups[1].Value
if (-not $version) { throw '请检查 SKILL.md 的 metadata.version。' }
$claudeText = $sourceText.Insert($header.Groups['yaml'].Index + $yaml.Length, "disable-model-invocation: true`n")
$claudeHash = Get-BytesHash ($utf8.GetBytes($claudeText))
$metadata = [IO.File]::ReadAllText((Join-Path $sourcePath 'agents/openai.yaml'), $utf8)
if ($metadata -cnotmatch '(?m)^[ \t]+allow_implicit_invocation:[ \t]*false[ \t]*\r?$') {
  throw 'agents/openai.yaml 缺少 Codex 显式调用设置。'
}

function Get-DocAnchors([string]$FilePath) {
  $anchors = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
  $fence = ''
  foreach ($line in [IO.File]::ReadAllLines($FilePath, $utf8)) {
    if ($line -match '^ {0,3}(`{3,}|~{3,})(.*)$') {
      $mark = $Matches[1]
      if (-not $fence) { $fence = $mark }
      elseif ($mark[0] -eq $fence[0] -and $mark.Length -ge $fence.Length -and -not $Matches[2].Trim()) { $fence = '' }
      continue
    }
    if ($fence) { continue }
    if ($line -match '^#{1,6}\s+(.+?)\s*$') {
      $slug = $Matches[1].Trim().ToLowerInvariant()
      $slug = $slug -replace '`', ''
      $slug = $slug -replace '[^\p{L}\p{N}\s_-]', ''
      $slug = $slug -replace '\s+', '-'
      if ($slug) { [void]$anchors.Add($slug) }
    }
  }
  return $anchors
}

function Assert-PackageDocs {
  $anchorCache = @{}
  foreach ($relative in ($package | Where-Object { $_ -like '*.md' })) {
    $fence = ''
    foreach ($line in [IO.File]::ReadAllLines((Join-Path $sourcePath $relative), $utf8)) {
      if ($line -match '^ {0,3}(`{3,}|~{3,})(.*)$') {
        $mark = $Matches[1]
        if (-not $fence) { $fence = $mark }
        elseif ($mark[0] -eq $fence[0] -and $mark.Length -ge $fence.Length -and -not $Matches[2].Trim()) { $fence = '' }
        continue
      }
      if ($fence) { continue }
      foreach ($link in [regex]::Matches($line, '\]\(([A-Za-z0-9_./-]+\.md)(#[^)]*)?\)')) {
        $linked = [IO.Path]::GetFullPath((Join-Path (Split-Path -Parent (Join-Path $sourcePath $relative)) $link.Groups[1].Value))
        if (-not $linked.StartsWith($sourcePath + '\', $pathComparison) -or $linked.Substring($sourcePath.Length + 1).Replace('\', '/') -cnotin $package) {
          throw "$relative 的链接未纳入安装清单：$($link.Groups[1].Value)"
        }
        $anchor = $link.Groups[2].Value
        if ($anchor) {
          $frag = $anchor.Substring(1)
          if (-not $anchorCache.ContainsKey($linked)) {
            $anchorCache[$linked] = Get-DocAnchors $linked
          }
          if (-not $anchorCache[$linked].Contains($frag)) {
            throw "$relative 的锚点链接无效：$($link.Groups[1].Value)$anchor"
          }
        }
      }
    }
    if ($fence) { throw "$relative 中存在未闭合的代码块。" }
  }
}

Assert-PackageDocs
if ($Validate) { Write-Host "源文件校验通过：$skillName $version（$($package.Count) 个文件）"; return }
$packageHash = Get-BytesHash ($utf8.GetBytes((($package | ForEach-Object { "$($sourceHashes[$_])  $_" }) -join "`n") + "`n"))

function Resolve-MarkerSource([string]$Value, [string]$Parent) {
  # 兼容旧版 Git Bash 写入的 /c/… 来源和相对链接。
  if ($Value -match '^/([A-Za-z])/(.*)$') { $Value = "$($Matches[1]):\$($Matches[2])" }
  if (-not [IO.Path]::IsPathRooted($Value)) { $Value = Join-Path $Parent $Value }
  [IO.Path]::GetFullPath($Value).TrimEnd('\', '/')
}

function Test-Payload([string]$Root, [string]$Platform) {
  foreach ($relative in $package) {
    try { $actual = Get-BytesHash ([IO.File]::ReadAllBytes((Get-PackageFile $Root $relative))) }
    catch { return $false }
    $expected = $sourceHashes[$relative]
    if ($relative -ceq 'SKILL.md' -and $Platform -eq 'claude') { $expected = $claudeHash }
    if ($actual -ne $expected) { return $false }
  }
  return $true
}

function Get-InstallState($Entry) {
  $item = Get-ExistingItem $Entry.Path
  if (-not $item) { return 'missing' }
  if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    $link = @($item.Target) | Select-Object -First 1
    if ($link -and $item.LinkType -in @('Junction', 'SymbolicLink') -and
        (Resolve-MarkerSource $link $Entry.Root).Equals($sourcePath, $pathComparison)) {
      # Claude 需要专属调用设置，旧联接只在显式同步时备份并换成副本。
      if ($Entry.Platform -ne 'codex' -or -not $DevLink) { return 'legacyLink' }
      return 'link'
    }
    return 'foreign'
  }
  if (-not $item.PSIsContainer) { return 'foreign' }
  $marker = Get-ExistingItem (Join-Path $Entry.Path '.lxl-skills-install')
  if (-not $marker -or $marker.PSIsContainer -or ($marker.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return 'foreign' }
  $fields = @{}
  foreach ($line in [IO.File]::ReadAllLines($marker.FullName, $utf8)) {
    if ($line -cmatch '^([a-z_]+)=(.*)$') {
      if ($fields.ContainsKey($Matches[1])) { return 'foreign' }
      $fields[$Matches[1]] = $Matches[2]
    }
  }
  $platform = if ($fields.platform -eq 'Claude Code') { 'claude' } else { $fields.platform }
  if (-not $fields.source -or $fields.skill -cne $skillName -or $platform -ne $Entry.Platform -or
      -not (Resolve-MarkerSource $fields.source $Entry.Root).Equals($sourcePath, $pathComparison)) { return 'foreign' }
  if ($fields.schema_version -eq '1' -and $fields.source_hash -eq $packageHash -and (Test-Payload $Entry.Path $Entry.Platform)) { return 'copy' }
  return 'stale'
}

$customDirs = [bool]($ClaudeDir -or $CodexDir -or $AntigravityDir)
$agentsRoot = Join-Path $HOME '.agents/skills'
if (-not $customDirs) {
  $ClaudeDir = Join-Path $(if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $HOME '.claude' }) 'skills'
  $CodexDir = if ($env:CODEX_HOME) { Join-Path $env:CODEX_HOME 'skills' } else { $agentsRoot }
  $defaultAntigravityDir = Join-Path $HOME '.gemini/config/skills'
  if (Test-Path -LiteralPath $defaultAntigravityDir -PathType Container) { $AntigravityDir = $defaultAntigravityDir }
}

function New-InstallEntry([string]$Platform, [string]$Directory, [switch]$Retire) {
  $root = Get-AbsolutePath $Directory
  if ($root -eq [IO.Path]::GetPathRoot($root)) { throw "请选择具体技能目录：$Directory" }
  Assert-PlainDirectory $root
  $target = Join-Path $root $skillName
  $maintenance = "$root.lxl-skills-backups"
  if ($sourcePath.Equals($target, $pathComparison) -or $sourcePath.StartsWith($target + '\', $pathComparison) -or
      $root.StartsWith($sourcePath + '\', $pathComparison) -or $root.Equals($sourcePath, $pathComparison) -or
      $sourcePath.Equals($maintenance, $pathComparison) -or $sourcePath.StartsWith($maintenance + '\', $pathComparison)) {
    throw "安装路径与技能源码重叠：$target"
  }
  [pscustomobject]@{ Platform = $Platform; Root = $root; Path = $target; Maintenance = $maintenance; Retire = $Retire.IsPresent; Action = ''; Lock = $null;
    LockPath = ''; Run = ''; Stage = ''; Backup = ''; Published = $false; BackedUp = $false }
}

$entries = @(
  if ($ClaudeDir) { New-InstallEntry 'claude' $ClaudeDir }
  if ($CodexDir) { New-InstallEntry 'codex' $CodexDir }
  if ($AntigravityDir) { New-InstallEntry 'antigravity' $AntigravityDir }
)
if ($CodexDir -and (-not $customDirs -or -not ($Doctor -or $Uninstall -or $PruneBackups))) {
  # Codex 会同时发现这几个目录。默认同步只给选中的入口发布，其余同源安装只移入备份。
  $selected = Get-AbsolutePath $CodexDir
  $knownRoots = @($agentsRoot, (Join-Path $HOME '.codex/skills'))
  if ($env:CODEX_HOME) {
    $configured = Get-AbsolutePath (Join-Path $env:CODEX_HOME 'skills')
    if ($configured -notin $knownRoots) { $knownRoots += $configured }
  }
  foreach ($alternate in $knownRoots) {
    if ($selected -notin $knownRoots -or $alternate -eq $selected -or
        -not (Get-ExistingItem (Join-Path $alternate $skillName))) { continue }
    if ($customDirs) { throw "Codex 已有入口：$alternate\$skillName。请使用不带目录的 -Sync 合并，或先显式卸载旧入口。" }
    $entries += New-InstallEntry 'codex' $alternate -Retire
  }
}
for ($i = 0; $i -lt $entries.Count; $i++) {
  for ($j = $i + 1; $j -lt $entries.Count; $j++) {
    $a = $entries[$i]; $b = $entries[$j]
    if ($a.Root.Equals($b.Root, $pathComparison) -or $a.Root.StartsWith($b.Root + '\', $pathComparison) -or
        $b.Root.StartsWith($a.Root + '\', $pathComparison) -or $a.Root.Equals($b.Maintenance, $pathComparison) -or
        $b.Root.Equals($a.Maintenance, $pathComparison) -or
        $a.Root.StartsWith($b.Maintenance + '\', $pathComparison) -or
        $b.Root.StartsWith($a.Maintenance + '\', $pathComparison)) {
      throw "请为不同客户端使用互相独立的目录：$($a.Platform) 与 $($b.Platform)。"
    }
  }
}

$stateLabels = @{ missing = '未安装'; link = '链接指向当前源'; copy = '副本校验通过'; stale = '副本待同步或有本地改动'; foreign = '已有内容，来源不匹配' }
$stateLabels.legacyLink = '链接指向当前源，需用 -Sync 迁移为稳定副本'
$stateLabels.extra = 'Codex 多余入口，请用不带目录的 -Sync 备份移出'
if ($Doctor) {
  Write-Host "源码版本 $version"
  $healthy = $true
  foreach ($entry in $entries) {
    $state = Get-InstallState $entry
    if ($entry.Retire -and $state -ne 'foreign') { $state = 'extra' }
    Write-Host "$($entry.Platform) | $($stateLabels[$state]) | $($entry.Path)"
    $diagnosticLock = Join-Path $entry.Maintenance 'install.lock'
    if (Get-ExistingItem $diagnosticLock) {
      Write-Host "安装锁待核实：$diagnosticLock；先核实安装进程，勿直接删除。"
    }
    if (Test-Path -LiteralPath $entry.Maintenance -PathType Container) {
      $batches = @(Get-ChildItem -LiteralPath $entry.Maintenance -Directory -Force | Sort-Object Name -Descending)
      $previousList = @()
      foreach ($batch in $batches) {
        if ($batch.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        $staged = Join-Path $batch.FullName 'new'
        if (Get-ExistingItem $staged) { Write-Host "恢复现场（new）：$staged；核实目标归属后再恢复。" }
        $prev = Join-Path $batch.FullName 'previous'
        if (Get-ExistingItem $prev) { $previousList += $prev }
      }
      $showLimit = if ($VerboseBackups) { $previousList.Count } else { 3 }
      for ($idx = 0; $idx -lt [Math]::Min($showLimit, $previousList.Count); $idx++) {
        Write-Host "恢复现场（previous）：$($previousList[$idx])；核实目标归属后再恢复。"
      }
      if (-not $VerboseBackups -and $previousList.Count -gt $showLimit) {
        $hidden = $previousList.Count - $showLimit
        Write-Host "另有 $hidden 份历史备份未展开；可用 -Doctor -VerboseBackups 查看全部，或用 -PruneBackups -Keep 5 -DryRun 预览清理。"
      }
    }
    if ($state -notin @('copy', 'link')) { $healthy = $false }
  }
  if (-not $healthy) { throw '存在缺失、过期、多余或来源不匹配的安装。' }
  return
}

if ($PruneBackups) {
  # 仅清理格式匹配的纯 previous 历史备份批次，跳过中断现场（含 new）、未知目录及联接。
  $batchPattern = '^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{8,}$'
  try {
    if (-not $DryRun) {
      foreach ($entry in $entries) {
        if (-not (Test-Path -LiteralPath $entry.Maintenance -PathType Container)) { continue }
        Assert-PlainDirectory $entry.Maintenance
        $entry.LockPath = Join-Path $entry.Maintenance 'install.lock'
        $entry.Lock = [IO.File]::Open($entry.LockPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
      }
    }
    foreach ($entry in $entries) {
      if (-not (Test-Path -LiteralPath $entry.Maintenance -PathType Container)) {
        Write-Host "$($entry.Platform) | 无备份目录 | $($entry.Maintenance)"
        continue
      }
      Assert-PlainDirectory $entry.Maintenance
      $eligible = @()
      $skipped = @()
      foreach ($batch in (Get-ChildItem -LiteralPath $entry.Maintenance -Directory -Force | Sort-Object Name -Descending)) {
        if (($batch.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $batch.Name -cnotmatch $batchPattern) {
          $skipped += $batch.FullName
          continue
        }
        $children = @(Get-ChildItem -LiteralPath $batch.FullName -Force)
        $prevItem = if ($children.Count -eq 1 -and $children[0].Name -ceq 'previous') { $children[0] } else { $null }
        if (-not $prevItem -or ($prevItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
          $skipped += $batch.FullName
          continue
        }
        $eligible += $batch
      }
      $kept = @($eligible | Select-Object -First $Keep)
      $toRemove = @($eligible | Select-Object -Skip $Keep)
      $verb = if ($DryRun) { '预计清理' } else { '已清理' }
      Write-Host "$($entry.Platform) | 保留 $($kept.Count) 份，${verb} $($toRemove.Count) 份，跳过 $($skipped.Count) 份 | $($entry.Maintenance)"
      foreach ($batch in $toRemove) {
        if ($DryRun) {
          Write-Host "  [DryRun] 删除历史备份：$($batch.FullName)"
        } else {
          Remove-Item -LiteralPath $batch.FullName -Recurse -Force
          Write-Host "  已删除历史备份：$($batch.FullName)"
        }
      }
      foreach ($path in $skipped) {
        Write-Host "  跳过非标准或含中断现场的目录：$path"
      }
    }
  } finally {
    foreach ($entry in $entries) {
      if ($entry.Lock) {
        $entry.Lock.Dispose()
        try { Remove-Item -LiteralPath $entry.LockPath -Force }
        catch { Write-Warning "无法清理本次安装锁：$($entry.LockPath)" }
      }
    }
  }
  return
}

function Set-InstallActions {
  foreach ($entry in $entries) {
    $state = Get-InstallState $entry
    if ($entry.Retire -and -not ($Sync -or $Uninstall)) {
      throw "Codex 已有其他入口：$($entry.Path)。请用 -Sync -DryRun 预览，再用 -Sync 备份移出。"
    }
    $remove = $Uninstall -or $entry.Retire
    $entry.Action = switch ($state) {
      'foreign' { throw "已有内容不属于本安装器，操作停止：$($entry.Path)" }
      'legacyLink' {
        if ($remove) { '卸载并备份'; break }
        if (-not $Sync) { throw '旧联接请先用 -Sync -DryRun 预览，再用 -Sync 备份迁移。' }
        '迁移并备份'
      }
      'missing' { if ($remove) { '保留' } else { '安装' } }
      default {
        if ($remove) { '卸载并备份' }
        elseif ($state -eq 'stale' -and $Sync) { '同步并备份' }
        elseif ($state -eq 'stale') { throw "检测到来源匹配的旧副本，请用 -Sync 更新：$($entry.Path)" }
        else { '保留' }
      }
    }
  }
}

function Move-InstallEntry([string]$From, [string]$FromRoot, [string]$To, [string]$ToRoot) {
  foreach ($dir in @($FromRoot, $ToRoot)) { Assert-PlainDirectory $dir }
  if (-not ([IO.Path]::GetDirectoryName($From).Equals($FromRoot, $pathComparison)) -or
      -not ([IO.Path]::GetDirectoryName($To).Equals($ToRoot, $pathComparison))) { throw '拒绝移动安装目录以外的路径。' }
  # 同卷重命名由系统拒绝覆盖现有目标，移动联接时只移动目录项。
  [IO.Directory]::Move($From, $To)
}

function New-StagedPayload($Entry) {
  if ($DevLink -and $Entry.Platform -eq 'codex' -and $Entry.Action -eq '安装') {
    try { New-Item -ItemType Junction -Path $Entry.Stage -Target $sourcePath -ErrorAction Stop | Out-Null; return }
    catch { if (Get-ExistingItem $Entry.Stage) { throw } }
  }
  [IO.Directory]::CreateDirectory($Entry.Stage) | Out-Null
  foreach ($relative in $package) {
    $destination = Join-Path $Entry.Stage $relative
    [IO.Directory]::CreateDirectory((Split-Path -Parent $destination)) | Out-Null
    if ($relative -ceq 'SKILL.md' -and $Entry.Platform -eq 'claude') { [IO.File]::WriteAllText($destination, $claudeText, $utf8) }
    else { [IO.File]::Copy((Get-PackageFile $sourcePath $relative), $destination, $false) }
  }
  if (-not (Test-Payload $Entry.Stage $Entry.Platform)) { throw '副本校验失败，可能在安装中途改动了源文件。' }
  $installedAt = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
  $marker = @("source=$sourcePath", "skill=$skillName", "platform=$($Entry.Platform)", "source_hash=$packageHash", "installed_at=$installedAt", 'schema_version=1')
  [IO.File]::WriteAllText((Join-Path $Entry.Stage '.lxl-skills-install'), ($marker -join "`n") + "`n", $utf8)
}

Set-InstallActions
foreach ($entry in $entries) { Write-Host "$($entry.Platform) | $($entry.Action) | $($entry.Path)" }
if ($DryRun -or -not ($entries | Where-Object Action -ne '保留')) { return }

try {
  # 先锁定并重新预检，再准备所选平台的内容。任意一端准备失败时原安装仍可使用。
  foreach ($entry in $entries) {
    Assert-PlainDirectory $entry.Maintenance
    [IO.Directory]::CreateDirectory($entry.Maintenance) | Out-Null
    $entry.LockPath = Join-Path $entry.Maintenance 'install.lock'
    $entry.Lock = [IO.File]::Open($entry.LockPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
  }
  Set-InstallActions
  foreach ($entry in ($entries | Where-Object Action -ne '保留')) {
    $entry.Run = Join-Path $entry.Maintenance ([DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [Guid]::NewGuid().ToString('N'))
    $entry.Stage = Join-Path $entry.Run 'new'
    $entry.Backup = Join-Path $entry.Run 'previous'
    Assert-PlainDirectory $entry.Run
    [IO.Directory]::CreateDirectory($entry.Run) | Out-Null
    if ($entry.Action -ne '卸载并备份') { New-StagedPayload $entry }
  }
  foreach ($entry in ($entries | Where-Object Action -ne '保留')) {
    [IO.Directory]::CreateDirectory($entry.Root) | Out-Null
    if ($entry.Action -ne '安装') {
      $allowed = if ($entry.Action -eq '迁移并备份') { @('legacyLink') } else { @('link', 'legacyLink', 'copy', 'stale') }
      if ((Get-InstallState $entry) -notin $allowed) { throw "安装在操作期间发生变化：$($entry.Path)" }
      Move-InstallEntry $entry.Path $entry.Root $entry.Backup $entry.Run
      $entry.BackedUp = $true
      Write-Host "已备份：$($entry.Backup)"
    }
    if ($entry.Action -ne '卸载并备份') {
      Move-InstallEntry $entry.Stage $entry.Run $entry.Path $entry.Root
      $entry.Published = $true
    }
  }
} catch {
  for ($index = $entries.Count - 1; $index -ge 0; $index--) {
    $entry = $entries[$index]
    try {
      if ($entry.Published) { Move-InstallEntry $entry.Path $entry.Root $entry.Stage $entry.Run }
      if ($entry.BackedUp) { Move-InstallEntry $entry.Backup $entry.Run $entry.Path $entry.Root }
    } catch { Write-Warning "无法自动回滚，请保留现场并查看：$($entry.Run)" }
    if ($entry.Stage -and (Get-ExistingItem $entry.Stage)) { Write-Warning "保留已生成的临时内容：$($entry.Stage)" }
  }
  throw
} finally {
  foreach ($entry in $entries) {
    if ($entry.Run -and (Test-Path -LiteralPath $entry.Run -PathType Container) -and
        -not (Get-ChildItem -LiteralPath $entry.Run -Force | Select-Object -First 1)) {
      try { [IO.Directory]::Delete($entry.Run, $false) }
      catch { Write-Warning "保留临时目录：$($entry.Run)" }
    }
    if ($entry.Lock) {
      $entry.Lock.Dispose()
      try { Remove-Item -LiteralPath $entry.LockPath -Force }
      catch { Write-Warning "无法清理本次安装锁：$($entry.LockPath)" }
    }
  }
}

if ($Uninstall) { Write-Host '已从所选技能目录移出，原安装保留在备份。' }
else { Write-Host '安装完成。在 Codex 输入 $lxl-skills 或在 Claude Code 输入 /lxl-skills。' }
