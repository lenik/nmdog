# bash completion for nmdog

_nmdog()
{
	local cur prev words cword cmd i
	_init_completion || return

	for ((i = 1; i < cword; i++)); do
		case ${words[i]} in
			save|load|watch|up|down|install|remove) cmd=${words[i]}; break ;;
		esac
	done

	local common='--verbose --quiet --help'
	local recovery='--dry-run --timeout --skip-busy --no-restart-nm --no-enable-networking'

	if [[ -z $cmd ]]; then
		if [[ $cur == -* ]]; then
			COMPREPLY=($(compgen -W "$common --version" -- "$cur"))
		else
			COMPREPLY=($(compgen -W 'save load watch up down install remove' -- "$cur"))
		fi
		return
	fi

	case $prev in
		-o|--output) _filedir; return ;;
		-c|--name|-x|--exclude)
			if [[ $cmd == save ]]; then
				COMPREPLY=($(compgen -W "$(nmcli -g NAME connection show 2>/dev/null)" -- "$cur"))
			fi
			return ;;
		-u|--uuid)
			COMPREPLY=($(compgen -W "$(nmcli -g UUID connection show 2>/dev/null)" -- "$cur"))
			return ;;
		-d|--device)
			COMPREPLY=($(compgen -W "$(nmcli -g DEVICE device status 2>/dev/null)" -- "$cur"))
			return ;;
		-t|--type)
			if [[ $cmd == save ]]; then
				COMPREPLY=($(compgen -W 'ethernet wifi bridge bond team vlan vpn wireguard' -- "$cur"))
			fi
			return ;;
		-i|--interval|-m|--max-tries|--max-try|-F|--fault-threshold|--cooldown|--timeout)
			return ;;
	esac

	if [[ $cur == -* ]]; then
		local opts
		case $cmd in
			save) opts='--output --name --exclude --uuid --type --device --all --external --autoconnect' ;;
			load) opts="--force $recovery" ;;
			install) opts='--force --now' ;;
			watch) opts="--interval --max-tries --fault-threshold --cooldown --once $recovery" ;;
		esac
		COMPREPLY=($(compgen -W "$opts $common" -- "$cur"))
		return
	fi

	if [[ $cmd == save ]]; then
		COMPREPLY=($(compgen -W "$(nmcli -g NAME connection show 2>/dev/null)" -- "$cur"))
	else
		_filedir
	fi
}

complete -F _nmdog nmdog
