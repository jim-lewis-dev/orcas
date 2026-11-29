# Bash completion for ORCAS. Source this file to enable it in the current shell.
# No aliases, shell options, readline settings, or startup files are changed.

_orcas_completion_root=$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")

_orcas_complete()
{
    local python="$_orcas_completion_root/.venv/bin/python" mode item
    local -a response=()
    COMPREPLY=()
    [[ -x $python ]] || python=python3
    while IFS= read -r -d '' item; do
        response+=("$item")
    done < <("$python" "$_orcas_completion_root/completion.py" \
        "$COMP_LINE" "$COMP_POINT" "${COMP_WORDS[0]}" \
        "${COMP_WORDS[COMP_CWORD]}" 2>/dev/null)
    ((${#response[@]})) || return 0
    mode=${response[0]}
    COMPREPLY=("${response[@]:1}")
    if [[ $mode == files ]]; then
        compopt -o filenames 2>/dev/null || :
    elif [[ $mode == jobs ]]; then
        compopt -o noquote 2>/dev/null || :
    fi
    return 0
}

complete -F _orcas_complete orcas orcas-remote
