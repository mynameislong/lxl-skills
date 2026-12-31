#!/usr/bin/env bash
set -eo pipefail

die() { printf '%s\n' "$*" >&2; exit 1; }
exists() { [ -e "$1" ] || [ -L "$1" ]; }

source_dir="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
action=install
dry_run=0
keep_backups=5
verbose_backups=0
dev_link=0
directories=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --sync|--doctor|--validate|--uninstall|--prune-backups)
      [ "$action" = install ] || die '只能选择一个操作。'
      action="${1#--}" ;;
    --dry-run) dry_run=1 ;;
    --verbose-backups) verbose_backups=1 ;;
    --dev-link) dev_link=1 ;;
    --keep)
      shift
      [ "$#" -gt 0 ] || die '--keep 需要正整数参数。'
      [[ "$1" =~ ^[1-9][0-9]*$ ]] || die '--keep 必须为大于等于 1 的整数。'
      keep_backups="$1" ;;
    --help|-h)
      printf '用法：bash scripts/install.sh [--sync | --doctor | --validate | --uninstall | --prune-backups] [--dry-run] [--keep N] [--verbose-backups] [Claude skills 目录] [Codex skills 目录]\n'
      exit 0 ;;
    --*) die "未知选项：$1" ;;
    *) directories[${#directories[@]}]="$1" ;;
  esac
  shift
done
[ "${#directories[@]}" -le 2 ] || die '最多指定 Claude 和 Codex 两个技能目录。'

claude_root="${directories[0]-}"
codex_root="${directories[1]-}"
if [ "${#directories[@]}" -eq 0 ]; then
  claude_root="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills"
  codex_root="${CODEX_HOME:-$HOME/.agents}/skills"
else
  [[ "$claude_root$codex_root" =~ [^[:space:]] ]] || die '请至少指定一个技能目录。'
fi

if command -v cygpath >/dev/null 2>&1; then
  # Git Bash 只转交参数，由 PowerShell 全程处理 Windows 目录联接、备份与回滚。
  args=()
  case "$action" in
    sync) args+=(-Sync) ;; doctor) args+=(-Doctor) ;; validate) args+=(-Validate) ;;
    uninstall) args+=(-Uninstall) ;; prune-backups) args+=(-PruneBackups -Keep "$keep_backups") ;;
  esac
  if [ "$dry_run" -eq 1 ]; then args+=(-DryRun); fi
  if [ "$verbose_backups" -eq 1 ]; then args+=(-VerboseBackups); fi
  if [ "$dev_link" -eq 1 ]; then args+=(-DevLink); fi
  # 无位置参数时由 PowerShell 自动识别平台；显式目录允许用空串占位。
  if [ "${#directories[@]}" -gt 0 ]; then
    if [ -n "$claude_root" ]; then args+=(-ClaudeDir "$(cygpath -aw "$claude_root")"); fi
    if [ -n "$codex_root" ]; then args+=(-CodexDir "$(cygpath -aw "$codex_root")"); fi
  fi
  exec powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(cygpath -aw "$source_dir/scripts/install.ps1")" "${args[@]}"
fi

if command -v sha256sum >/dev/null 2>&1; then hash_command=(sha256sum)
elif command -v shasum >/dev/null 2>&1; then hash_command=(shasum -a 256)
else die '需要系统提供 sha256sum 或 shasum。'; fi
hash() { "${hash_command[@]}" | awk '{print $1}'; }

package=()
hashes=()
package_file="$source_dir/scripts/package.txt"
[ -f "$package_file" ] && [ ! -L "$package_file" ] || die '缺少普通文件 scripts/package.txt。'
regular_file() {
  local root="$1" relative="$2" part prefix="$1"
  local parts=()
  IFS=/ read -r -a parts <<< "$relative"
  for part in "${parts[@]}"; do
    prefix="$prefix/$part"
    [ ! -L "$prefix" ] || return 1
  done
  [ -d "$root" ] && [ ! -L "$root" ] && [ -f "$prefix" ]
}
while IFS= read -r relative || [ -n "$relative" ]; do
  relative="${relative%$'\r'}"
  [ -n "$relative" ] || continue
  [[ "$relative" =~ ^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*(/[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*)*$ ]] || die "安装清单路径无效：$relative"
  for listed in "${package[@]}"; do [ "$listed" != "$relative" ] || die "安装清单路径重复：$relative"; done
  regular_file "$source_dir" "$relative" || die "缺少普通文件：$relative"
  package+=("$relative")
  hashes+=("$(hash < "$source_dir/$relative")")
done < "$package_file"

included() { printf '%s\n' "${package[@]}" | grep -Fxq -- "$1"; }
for relative in SKILL.md agents/openai.yaml scripts/package.txt; do
  included "$relative" || die "安装清单缺少：$relative"
done
skill_file="$source_dir/SKILL.md"
version="$(awk -F '"' '/^ +version: +"/ {print $2; exit}' "$skill_file")"
[[ "$version" =~ ^[0-9A-Za-z.-]+$ ]] || die '请检查 SKILL.md 的 metadata.version。'
skill_name="$(awk '
  { sub(/\r$/, ""); if (NR==1) { sub(/^\357\273\277/, ""); if ($0!="---") exit 1; next } }
  /^---[ \t]*$/ { closed=1; exit }
  /^name:/ { names++; name=$0; sub(/^name:[ \t]*/, "", name); sub(/[ \t]*$/, "", name) }
  /^description:[ \t]*[^ \t]/ { desc=1 }
  /^disable-model-invocation:/ { invalid=1 }
  END { if (!closed || names!=1 || !desc || invalid) exit 1; print name }
' "$skill_file")" || die 'SKILL.md 缺少有效的 YAML 头或包含 Claude 专属调用设置。'
[[ "$skill_name" =~ ^[a-z0-9]+(-[a-z0-9]+)*$ ]] && [ "${#skill_name}" -le 64 ] || die 'SKILL.md 中的 name 无效。'
grep -Eq $'^[ \t]+allow_implicit_invocation:[ \t]*false[ \t]*\r?$' "$source_dir/agents/openai.yaml" || die '缺少 Codex 显式调用设置。'

# 只处理围栏外的包内 Markdown 链接。校验器与复制共用同一份清单。
for relative in "${package[@]}"; do
  case "$relative" in *.md) ;; *) continue ;; esac
  links="$(awk '
    { sub(/\r$/, "") }
    match($0, /^ ? ? ?(```+|~~~+)/) {
      mark=substr($0,RSTART,RLENGTH); sub(/^ +/, "", mark); rest=substr($0,RLENGTH+1)
      if (!fence) fence=mark
      else if (substr(fence,1,1)==substr(mark,1,1) && length(mark)>=length(fence) && rest~/^[ \t]*$/) fence=""
      next
    }
    !fence {
      line=$0
      while (match(line, /\]\([[:alnum:]_.\/-]+\.md(#[^)]*)?\)/)) {
        link=substr(line,RSTART+2,RLENGTH-3); print link
        line=substr(line,RSTART+RLENGTH)
      }
    }
    END { if(fence) exit 1 }
  ' "$source_dir/$relative")" || die "$relative 中存在未闭合的代码块。"
  while IFS= read -r full_link; do
    [ -n "$full_link" ] || continue
    link="${full_link%%#*}"
    anchor=""
    if [ "$full_link" != "$link" ]; then anchor="${full_link#*#}"; fi
    link_parent="$(cd -- "$source_dir/$(dirname -- "$relative")/$(dirname -- "$link")" && pwd -P)" || die "$relative 中链接不可读：$link"
    case "$link_parent/" in "$source_dir/"*) ;; *) die "$relative 中链接超出安装清单：$link" ;; esac
    link_path="${link_parent#"$source_dir"}/$(basename -- "$link")"
    included "${link_path#/}" || die "$relative 的链接未纳入安装清单：$link"
    if [ -n "$anchor" ] && command -v python3 >/dev/null 2>&1; then
      python3 - "$source_dir/${link_path#/}" "$anchor" <<'PY' || die "$relative 的锚点链接无效：$full_link"
import re, sys
from pathlib import Path
text, want = Path(sys.argv[1]).read_text(encoding="utf-8"), sys.argv[2].lower()
fence = ""
found = False
for line in text.splitlines():
    m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
    if m:
        mark = m.group(1)
        if not fence:
            fence = mark
        elif mark[0] == fence[0] and len(mark) >= len(fence) and not m.group(2).strip():
            fence = ""
        continue
    if fence:
        continue
    hm = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
    if hm:
        slug = hm.group(1).strip().lower().replace("`", "")
        slug = re.sub(r"[^\w\s-]", "", slug, flags=re.UNICODE)
        slug = re.sub(r"\s+", "-", slug)
        if slug == want:
            found = True
            break
raise SystemExit(0 if found else 1)
PY
    fi
  done <<< "$links"
done
if [ "$action" = validate ]; then
  printf '源文件校验通过：%s %s（%s 个文件）\n' "$skill_name" "$version" "${#package[@]}"
  exit 0
fi

render_claude() {
  awk '{sub(/\r$/, ""); if (NR==1) sub(/^\357\273\277/, ""); if (/^---[ \t]*$/ && ++markers==2) print "disable-model-invocation: true"; print}' "$skill_file"
}
package_hash="$(for i in "${!package[@]}"; do printf '%s  %s\n' "${hashes[i]}" "${package[i]}"; done | hash)"
claude_hash="$(render_claude | hash)"

physical_path() {
  # 在缺失目录上先解析现有父目录。所有写入和校验使用同一个绝对路径。
  local path="$1" parent
  case "$path" in /*) ;; *) path="$PWD/$path" ;; esac
  path="${path%/}"
  if [ -z "$path" ]; then printf '/\n'; return; fi
  if [ -d "$path" ]; then (cd -- "$path" && pwd -P); return; fi
  if exists "$path"; then return 1; fi
  parent="$(physical_path "$(dirname -- "$path")")" || return 1
  case "${path##*/}" in ..|.) return 1 ;; esac
  printf '%s/%s\n' "${parent%/}" "${path##*/}"
}

candidates=()
clients=()
if [ -n "$claude_root" ]; then
  claude_root="$(physical_path "$claude_root")" || die "Claude 目录不可用：$claude_root"
  candidates+=("$claude_root")
  clients+=(claude)
fi
if [ -n "$codex_root" ]; then
  codex_root="$(physical_path "$codex_root")" || die "Codex 目录不可用：$codex_root"
  candidates+=("$codex_root")
  clients+=(codex)
fi
# 只有默认同步可以移出旧入口。显式安装不能在已知搜索目录再建一份。
known_roots=("$HOME/.agents/skills" "$HOME/.codex/skills")
if [ "${#directories[@]}" -eq 0 ]; then
  if [ -d "$HOME/.gemini/config/skills" ]; then
    candidates+=("$(physical_path "$HOME/.gemini/config/skills")")
    clients+=(antigravity)
  fi
  for directory in "${known_roots[@]}"; do
    alternate="$(physical_path "$directory")" || die "Codex 目录不可用：$directory"
    candidates+=("$alternate")
    clients+=(codex)
  done
elif [ -n "$codex_root" ] && [[ "$action" = install || "$action" = sync ]]; then
  if [ -n "${CODEX_HOME:-}" ]; then known_roots+=("$CODEX_HOME/skills"); fi
  selected_known=0
  other_entry=''
  for directory in "${known_roots[@]}"; do
    alternate="$(physical_path "$directory")" || continue
    if [ "$alternate" = "$codex_root" ] || [ "$alternate" -ef "$codex_root" ]; then
      selected_known=1
    elif exists "$alternate/$skill_name"; then
      other_entry="$alternate/$skill_name"
    fi
  done
  if [ "$selected_known" -eq 1 ] && [ -n "$other_entry" ]; then
    die "Codex 已有入口：$other_entry。请使用不带目录的 --sync 合并，或先显式卸载旧入口。"
  fi
fi
roots=()
platforms=()
targets=()
maintenances=()
for i in "${!candidates[@]}"; do
  root="${candidates[i]}"
  platform="${clients[i]}"
  # 跨平台副本的调用设置及归属不同；只有同平台别名可以共用一把锁。
  for j in "${!roots[@]}"; do
    if [ "$root" = "${roots[j]}" ] || [ "$root" -ef "${roots[j]}" ]; then
      [ "$platform" = "${platforms[j]}" ] || die "不同平台需要独立的技能目录：${platforms[j]} 与 $platform ($root)"
      continue 2
    fi
  done
  # 非主入口只处理已存在的安装，绝不向该目录发布。
  if [ "$platform" = codex ] && [ "$root" != "$codex_root" ] && ! exists "$root/$skill_name"; then continue; fi
  [ "$root" != / ] && [[ "$root" != *$'\n'* ]] || die '请选择普通技能目录。'
  target="$root/$skill_name"
  maintenance="$root.lxl-skills-backups"
  for j in "${!roots[@]}"; do
    case "$root/" in "${roots[j]}/"*|"${maintenances[j]}/"*) die "技能目录及备份目录需要独立：$root 与 ${roots[j]}" ;; esac
    case "${roots[j]}/" in "$root/"*|"$maintenance/"*) die "技能目录及备份目录需要独立：${roots[j]} 与 $root" ;; esac
  done
  case "$root/" in "$source_dir/"*) die '技能目录处于源码目录内。' ;; esac
  case "$source_dir/" in "$target/"*|"$maintenance/"*) die '安装或备份目标包含源码目录。' ;; esac
  roots+=("$root")
  platforms+=("$platform")
  targets+=("$target")
  maintenances+=("$maintenance")
done

check_payload() {
  local root="$1" platform="$2" i relative expected actual
  for i in "${!package[@]}"; do
    relative="${package[i]}"; expected="${hashes[i]}"
    if [ "$platform" = claude ] && [ "$relative" = SKILL.md ]; then expected="$claude_hash"; fi
    regular_file "$root" "$relative" || return 1
    actual="$(hash < "$root/$relative")" || return 1
    [ "$actual" = "$expected" ] || return 1
  done
}

state_of() {
  local target="$1" platform="$2" marker recorded_source recorded_platform
  if ! exists "$target"; then printf 'missing\n'; return; fi
  if [ -L "$target" ]; then
    if [ -d "$target" ] && [ "$(cd -- "$target" && pwd -P)" = "$source_dir" ]; then
      if [ "$platform" = codex ] && [ "$dev_link" -eq 1 ]; then printf 'link\n'; else printf 'legacyLink\n'; fi
    else printf 'foreign\n'; fi
    return
  fi
  if ! regular_file "$target" .lxl-skills-install; then printf 'foreign\n'; return; fi
  marker="$target/.lxl-skills-install"
  marker_value() { awk -v key="$1" 'index($0,key"=")==1 { n++; val=substr($0,length(key)+2); sub(/\r$/, "", val) } END { if(n==1) print val }' "$marker"; }
  recorded_platform="$(marker_value platform)"
  [ "$recorded_platform" != 'Claude Code' ] || recorded_platform=claude
  recorded_source="$(marker_value source)"
  if [ "$recorded_platform" != "$platform" ] || [ "$(marker_value skill)" != "$skill_name" ] ||
      [ -z "$recorded_source" ] || [ "$(physical_path "$recorded_source" 2>/dev/null || true)" != "$source_dir" ]; then
    printf 'foreign\n'
  elif [ "$(marker_value schema_version)" = 1 ] && [ "$(marker_value source_hash)" = "$package_hash" ] && check_payload "$target" "$platform"; then
    printf 'copy\n'
  else printf 'stale\n'; fi
}

state_label() {
  case "$1" in
    missing) printf '未安装' ;; link) printf '链接指向当前源' ;; copy) printf '副本校验通过' ;;
    stale) printf '副本待同步或有本地改动' ;; foreign) printf '已有内容，来源不匹配' ;;
    legacyLink) printf '链接指向当前源，需用 --sync 迁移为稳定副本' ;;
    extra) printf 'Codex 多余入口，请用不带目录的 --sync 备份移出' ;;
  esac
}
retire_codex() { [ "${platforms[$1]}" = codex ] && [ "${roots[$1]}" != "$codex_root" ]; }
if [ "$action" = doctor ]; then
  printf '源码版本 %s\n' "$version"
  unhealthy=0
  for i in "${!roots[@]}"; do
    state="$(state_of "${targets[i]}" "${platforms[i]}")"
    if retire_codex "$i" && [ "$state" != foreign ]; then state=extra; fi
    printf '%s | %s | %s\n' "${platforms[i]}" "$(state_label "$state")" "${targets[i]}"
    maintenance="${maintenances[i]}"
    if exists "$maintenance/install.lock"; then
      printf '安装锁待核实：%s；先核实安装进程，勿直接删除。\n' "$maintenance/install.lock"
    fi
    prev_list=()
    if [ -d "$maintenance" ] && [ ! -L "$maintenance" ]; then
      batches=()
      while IFS= read -r b; do
        [ -n "$b" ] && batches+=("$b")
      done < <(for p in "$maintenance"/*; do [ -d "$p" ] && [ ! -L "$p" ] && printf '%s\n' "$p"; done | sort -r)
      for batch in "${batches[@]}"; do
        if exists "$batch/new"; then
          printf '恢复现场（new）：%s；核实目标归属后再恢复。\n' "$batch/new"
        fi
        if exists "$batch/previous"; then
          prev_list+=("$batch/previous")
        fi
      done
    fi
    limit="${#prev_list[@]}"
    if [ "$verbose_backups" -eq 0 ] && [ "$limit" -gt 3 ]; then limit=3; fi
    for ((idx=0; idx<limit; idx++)); do
      printf '恢复现场（previous）：%s；核实目标归属后再恢复。\n' "${prev_list[idx]}"
    done
    if [ "$verbose_backups" -eq 0 ] && [ "${#prev_list[@]}" -gt 3 ]; then
      hidden=$(( ${#prev_list[@]} - 3 ))
      printf '另有 %d 份历史备份未展开；可用 --doctor --verbose-backups 查看全部，或用 --prune-backups --keep 5 --dry-run 预览清理。\n' "$hidden"
    fi
    case "$state" in copy|link) ;; *) unhealthy=1 ;; esac
  done
  exit "$unhealthy"
fi

if [ "$action" = prune-backups ]; then
  prune_locks=()
  for i in "${!roots[@]}"; do prune_locks[i]=''; done
  prune_cleanup() {
    for ((i=${#roots[@]}-1; i>=0; i--)); do
      if [ -n "${prune_locks[i]}" ]; then rmdir -- "${prune_locks[i]}" 2>/dev/null || printf '未能清理安装锁：%s\n' "${prune_locks[i]}" >&2; fi
    done
  }
  trap prune_cleanup EXIT
  if [ "$dry_run" -eq 0 ]; then
    for i in "${!roots[@]}"; do
      maintenance="${maintenances[i]}"
      [ -d "$maintenance" ] || continue
      [ ! -L "$maintenance" ] || die "备份目录不能是符号链接：$maintenance"
      mkdir -- "$maintenance/install.lock" || die "存在安装锁：$maintenance/install.lock"
      prune_locks[i]="$maintenance/install.lock"
    done
  fi
  for i in "${!roots[@]}"; do
    maintenance="${maintenances[i]}"
    if [ ! -d "$maintenance" ]; then
      printf '%s | 无备份目录 | %s\n' "${platforms[i]}" "$maintenance"
      continue
    fi
    [ ! -L "$maintenance" ] || die "备份目录不能是符号链接：$maintenance"
    eligible=()
    skipped=()
    while IFS= read -r batch; do
      [ -n "$batch" ] || continue
      name="${batch##*/}"
      if [ -L "$batch" ] || [[ ! "$name" =~ ^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{8,}$ ]]; then
        skipped+=("$batch")
        continue
      fi
      # 仅允许批次目录内只包含非符号链接的 previous 子项。
      children="$(find "$batch" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null || ls -A "$batch")"
      if [ "$children" != "previous" ] || [ -L "$batch/previous" ]; then
        skipped+=("$batch")
        continue
      fi
      eligible+=("$batch")
    done < <(for p in "$maintenance"/*; do [ -d "$p" ] && printf '%s\n' "$p"; done | sort -r)
    total="${#eligible[@]}"
    kept=$(( total < keep_backups ? total : keep_backups ))
    removed=$(( total - kept ))
    verb='已清理'
    [ "$dry_run" -eq 0 ] || verb='预计清理'
    printf '%s | 保留 %d 份，%s %d 份，跳过 %d 份 | %s\n' "${platforms[i]}" "$kept" "$verb" "$removed" "${#skipped[@]}" "$maintenance"
    for ((idx=keep_backups; idx<total; idx++)); do
      batch="${eligible[idx]}"
      if [ "$dry_run" -eq 1 ]; then
        printf '  [DryRun] 删除历史备份：%s\n' "$batch"
      else
        rm -rf -- "$batch"
        printf '  已删除历史备份：%s\n' "$batch"
      fi
    done
    for s in "${skipped[@]}"; do
      printf '  跳过非标准或含中断现场的目录：%s\n' "$s"
    done
  done
  exit 0
fi

actions=()
plan() {
  local operation
  for i in "${!roots[@]}"; do
    state="$(state_of "${targets[i]}" "${platforms[i]}")"
    operation="$action"
    if retire_codex "$i"; then
      [ "$action" != install ] || die "Codex 已有其他入口：${targets[i]}。请用 --sync --dry-run 预览，再用 --sync 备份移出。"
      operation=uninstall
    fi
    case "$state:$operation" in
      foreign:*) die "已有内容不属于本安装器，操作停止：${targets[i]}" ;;
      legacyLink:sync) actions[i]=迁移并备份 ;;
      legacyLink:uninstall) actions[i]=卸载并备份 ;;
      legacyLink:*) die '旧链接请先用 --sync --dry-run 预览，再用 --sync 备份迁移。' ;;
      missing:uninstall) actions[i]=保留 ;;
      missing:*) actions[i]=安装 ;;
      *:uninstall) actions[i]=卸载并备份 ;;
      stale:sync) actions[i]=同步并备份 ;;
      stale:*) die "检测到来源匹配的旧副本，请用 --sync 更新：${targets[i]}" ;;
      *) actions[i]=保留 ;;
    esac
  done
}
plan
for i in "${!roots[@]}"; do printf '%s | %s | %s\n' "${platforms[i]}" "${actions[i]}" "${targets[i]}"; done
has_changes=0
for i in "${!roots[@]}"; do [ "${actions[i]}" = 保留 ] || has_changes=1; done
if [ "$dry_run" -eq 1 ] || [ "$has_changes" -eq 0 ]; then exit 0; fi

locks=() runs=() published=() backed_up=()
for i in "${!roots[@]}"; do locks[i]=''; runs[i]=''; published[i]=0; backed_up[i]=0; done
mv_flags=(-n)
if mv --version >/dev/null 2>&1; then mv_flags+=(-T); fi
move_install_dir() {
  local from="$1" to="$2" entry_id actual_id
  exists "$from" && ! exists "$to" || return 1
  entry_id="$(ls -di -- "$from" | awk '{print $1}')" || return 1
  mv "${mv_flags[@]}" -- "$from" "$to" || return 1
  actual_id="$(ls -di -- "$to" | awk '{print $1}')" || return 1
  ! exists "$from" && [ "$entry_id" = "$actual_id" ]
}

finish() {
  local result=$? i
  trap - EXIT
  if [ "$result" -ne 0 ]; then
    for ((i=${#roots[@]}-1; i>=0; i--)); do
      if [ "${published[i]}" -eq 1 ]; then move_install_dir "${targets[i]}" "${runs[i]}/new" || printf '无法回退新安装：%s\n' "${targets[i]}" >&2; fi
      if [ "${backed_up[i]}" -eq 1 ]; then move_install_dir "${runs[i]}/previous" "${targets[i]}" || printf '请从备份恢复：%s\n' "${runs[i]}/previous" >&2; fi
      if [ -n "${runs[i]}" ] && exists "${runs[i]}/new"; then printf '保留已生成的临时内容：%s\n' "${runs[i]}/new" >&2; fi
    done
  fi
  for ((i=${#roots[@]}-1; i>=0; i--)); do
    if [ -n "${runs[i]}" ]; then rmdir -- "${runs[i]}" 2>/dev/null || true; fi
    if [ -n "${locks[i]}" ]; then rmdir -- "${locks[i]}" || printf '未能清理安装锁：%s\n' "${locks[i]}" >&2; fi
  done
  exit "$result"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# 组装并核对两端副本后再替换。每个技能目录有自己的锁，备份放在搜索范围之外。
for i in "${!roots[@]}"; do
  maintenance="${maintenances[i]}"
  [ ! -L "$maintenance" ] || die "备份目录不能是符号链接：$maintenance"
  mkdir -p -- "$maintenance"
  mkdir -- "$maintenance/install.lock" || die "存在安装锁：$maintenance/install.lock"
  locks[i]="$maintenance/install.lock"
done
plan
for i in "${!roots[@]}"; do
  [ "${actions[i]}" != 保留 ] || continue
  runs[i]="$(mktemp -d "${maintenances[i]}/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")"
  [ "${actions[i]}" != 卸载并备份 ] || continue
  stage="${runs[i]}/new"
  platform="${platforms[i]}"
  if [ "$dev_link" -eq 1 ] && [ "$platform" = codex ] && [ "${actions[i]}" = 安装 ]; then
    if ln -s -- "$source_dir" "$stage" 2>/dev/null && [ -L "$stage" ]; then continue; fi
    ! exists "$stage" || die "创建链接失败并留下目录：$stage"
  fi
  mkdir -- "$stage"
  for relative in "${package[@]}"; do
    mkdir -p -- "$stage/$(dirname -- "$relative")"
    if [ "$platform" = claude ] && [ "$relative" = SKILL.md ]; then render_claude > "$stage/$relative"
    else cp -p -- "$source_dir/$relative" "$stage/$relative"; fi
  done
  check_payload "$stage" "$platform" || die '副本校验失败，可能在安装中途改动了源文件。'
  printf 'source=%s\nskill=%s\nplatform=%s\nsource_hash=%s\ninstalled_at=%s\nschema_version=1\n' \
    "$source_dir" "$skill_name" "$platform" "$package_hash" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$stage/.lxl-skills-install"
done

for i in "${!roots[@]}"; do
  [ "${actions[i]}" != 保留 ] || continue
  target="${targets[i]}"
  mkdir -p -- "${roots[i]}"
  if [ "${actions[i]}" != 安装 ]; then
    case "${actions[i]}:$(state_of "$target" "${platforms[i]}")" in
      迁移并备份:legacyLink|卸载并备份:legacyLink|卸载并备份:link|卸载并备份:copy|卸载并备份:stale|同步并备份:stale) ;;
      *) die "安装在操作期间发生变化：$target" ;;
    esac
    move_install_dir "$target" "${runs[i]}/previous" || die "无法备份：$target"
    backed_up[i]=1
    printf '已备份：%s\n' "${runs[i]}/previous"
  fi
  if [ "${actions[i]}" != 卸载并备份 ]; then
    move_install_dir "${runs[i]}/new" "$target" || die "无法放置新安装：$target"
    published[i]=1
  fi
done

if [ "$action" = uninstall ]; then printf '已从所选技能目录移出，原安装保留在备份。\n'
else printf '安装完成。在 Codex 输入 $lxl-skills 或在 Claude Code 输入 /lxl-skills。\n'; fi
