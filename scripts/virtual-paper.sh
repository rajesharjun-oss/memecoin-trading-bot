#!/usr/bin/env bash
# Run as root on the existing paper VM. The directory argument contains only
# the lab modules from this revision. The running worker supplies its frozen image.
set -eu
mode=${1:?worker, commission or status}
code=${2:?absolute directory holding the lab modules}
state=/var/lib/memeops-virtual-paper/paired-v1
name=memeops-virtual-paired-v1
entry='import memecoin_bot; memecoin_bot.__path__.append("/lab"); from memecoin_bot.virtual_run import main; main()'
args=(--source /source/trade-state.sqlite3 --state /study/matched.sqlite3)
case "$mode" in
  status) exec docker exec "$name" python -B -c "$entry" status "${args[@]}" ;;
  worker) lifecycle=(--detach --name "$name" --restart unless-stopped) ;;
  commission) lifecycle=(--rm); args=(--source /source/trade-state.sqlite3 --state "/study/commission-${code##*/}.sqlite3") ;;
  *) exit 2 ;;
esac
test -f "$code/virtual_run.py"
install -d -m 0700 -o 10001 -g 10001 "$state"
image=$(docker inspect --format '{{.Image}}' memeops-paper-worker)
extra=()
if test -f /etc/memecoin-bot/candle-intake.env; then
  extra=(--env-file /etc/memecoin-bot/candle-intake.env)
fi
exec docker run "${lifecycle[@]}" --init --user 10001:10001 --read-only \
  --cap-drop=ALL --security-opt no-new-privileges --memory=512m --cpu-shares=256 \
  --tmpfs /tmp:size=32m,mode=1777 --log-opt max-size=1m --log-opt max-file=2 \
  --mount "type=bind,src=$code,dst=/lab,readonly" \
  --mount "type=bind,src=$state,dst=/study" \
  --mount type=volume,src=memeops-paper-state,dst=/source,readonly \
  --mount type=bind,src=/dev/null,dst=/source/paper-keypair.json,readonly \
  --tmpfs /source/backups:size=4k,mode=000 \
  --env-file /etc/memecoin-bot/bot.env "${extra[@]}" \
  -e LIVE_TRADING_ENABLED=false -e SOLANA_KEYPAIR_PATH= -e WALLET_PRIVATE_KEY= \
  -e OPENAI_API_KEY= -e NARRATIVE_OPENAI_ENABLED=false -e TELEGRAM_BOT_TOKEN= \
  -e TELEGRAM_CHAT_ID= -e ALERTS_ENABLED=false -e PUMP_API_KEY= -e COINGECKO_DEMO_API_KEY= \
  --entrypoint python "$image" -B -c "$entry" "$mode" "${args[@]}"
