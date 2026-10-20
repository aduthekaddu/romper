#!/usr/bin/env bash
set -euo pipefail

shell_interpreter() {
  local word words
  [[ $1 == '#!'* ]] || return 1
  read -r -a words <<<"${1#'#!'}"
  for word in ${words[@]+"${words[@]}"}; do
    case $word in
      env | */env | -* | *=*) continue ;;
    esac
    [[ ${word##*/} =~ ^[a-z]*sh$ || ${word##*/} == fish ]]
    return
  done
  return 1
}

files=()
wrong_shebang=()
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
done < <(git ls-files -z --cached --others --exclude-standard)

if ((${#wrong_shebang[@]})); then
  echo "Shell scripts must start with #!/usr/bin/env bash:" >&2
  printf '%s\n' "${wrong_shebang[@]}" >&2
  exit 1
fi
if ((${#files[@]})); then
  shellcheck "${files[@]}"
fi
