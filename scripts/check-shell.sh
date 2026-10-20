#!/usr/bin/env bash
set -euo pipefail

shells='^(sh|bash|dash|ash|ksh|mksh|pdksh|yash|zsh|csh|tcsh|fish)$'

shell_interpreter() {
  local rest=${1#'#!'} word
  [[ $1 == '#!'* ]] || return 1
  while [[ $rest =~ ^[[:space:]]*([^[:space:]]+)(.*)$ ]]; do
    word=${BASH_REMATCH[1]}
    rest=${BASH_REMATCH[2]}
    case $word in
      env | */env | -* | *=*) continue ;;
    esac
    [[ ${word##*/} =~ $shells ]]
    return
  done
  return 1
}

check_files() {
  local file first
  local -a files=() wrong_shebang=()
  while IFS= read -r -d '' file; do
    [[ -f $file ]] || continue
    first=
    IFS= read -r first <"$file" || true
    if [[ $file == *.sh ]] || shell_interpreter "$first"; then
      files+=("$file")
      if [[ $first != '#!/usr/bin/env bash' ]]; then
        wrong_shebang+=("$file")
      fi
    fi
  done
  if ((${#wrong_shebang[@]})); then
    echo "Shell scripts must start with #!/usr/bin/env bash:" >&2
    printf '%s\n' "${wrong_shebang[@]}" >&2
    return 1
  fi
  if ((${#files[@]})); then
    shellcheck "${files[@]}"
  fi
}

git ls-files -z --cached --others --exclude-standard | check_files
