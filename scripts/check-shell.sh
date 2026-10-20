#!/usr/bin/env bash
set -euo pipefail

shell_shebang='^#![[:space:]]*/[^[:space:]]*/(env([[:space:]]+-[^[:space:]]+)*[[:space:]]+)?((ba|da|k|mk|z|c|tc)?sh|fish)([[:space:]]|$)'
files=()
wrong_shebang=()
while IFS= read -r -d '' file; do
  [[ -f $file ]] || continue
  first=
  IFS= read -r first <"$file" || true
  if [[ $file == *.sh || $first =~ $shell_shebang ]]; then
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
