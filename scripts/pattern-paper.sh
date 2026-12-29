#!/usr/bin/env bash
# Start one isolated comparison on the existing Linux paper VM.
set -euo pipefail
mode=${1:?worker, status, or explain-pullback}
code=${2:?absolute immutable release directory}
name=memeops-pattern-paper-v1
state=/var/lib/memeops-virtual-paper/pattern-v1
entry='import memecoin_bot; memecoin_bot.__path__.append("/lab"); from memecoin_bot.pattern_run import main; main()'
args=(--source /source/trade-state.sqlite3 --state /study)
case "$mode" in
  explain-pullback)
    shift 2
    # Run the report from the operator's release in a separate, short-lived process.
    # The frozen worker modules are already mounted inside this paper container.
    exec docker exec -i memeops-memecoin-patterns-v1 python -B -c '
import memecoin_bot, sys
memecoin_bot.__path__.extend(("/lab", "/diagnostics"))
__package__ = "memecoin_bot"
exec(compile(sys.stdin.buffer.read(), "pullback_report.py", "exec"))
' "${args[@]}" "$@" < "$code/pullback_report.py" ;;
  status) exec docker exec "$name" python -B -c "$entry" status "${args[@]}" ;;
  worker) ;;
  *) exit 2 ;;
esac
test -f "$code/pattern_run.py"
install -d -m 0700 -o 10001 -g 10001 "$state"
reference=memeops-virtual-paired-v1
image=$(docker inspect --format '{{.Image}}' "$reference")
base_paper=$(docker exec "$reference" python -B -c 'from memecoin_bot import paper; print(paper.__file__)')
base_sha=$(docker exec "$reference" sha256sum "$base_paper" | cut -d' ' -f1)
# The bound paper module adds the revalidation method to this exact base version.
test "$base_sha" = 1f07436856abdf2c34cbc076475610254ac8da4ddd9d50ae8d8ed07b45ce88f0
extra=()
if test -f /etc/memecoin-bot/candle-intake.env; then
  extra=(--env-file /etc/memecoin-bot/candle-intake.env)
fi
exec docker run --detach --init --name "$name" --restart unless-stopped \
  --user 10001:10001 --read-only --cap-drop=ALL --security-opt no-new-privileges \
  --memory=384m --cpu-shares=128 --pids-limit=64 --tmpfs /tmp:size=32m,mode=1777 \
  --log-opt max-size=1m --log-opt max-file=2 \
  --mount "type=bind,src=$code,dst=/lab,readonly" \
  --mount "type=bind,src=$code/paper.py,dst=$base_paper,readonly" \
  --mount "type=bind,src=$state,dst=/study" \
  --mount type=volume,src=memeops-paper-state,dst=/source,readonly \
  --mount type=bind,src=/dev/null,dst=/source/paper-keypair.json,readonly \
  --tmpfs /source/backups:size=4k,mode=000 \
  --env-file /etc/memecoin-bot/bot.env "${extra[@]}" \
  -e LIVE_TRADING_ENABLED=false -e SOLANA_KEYPAIR_PATH= -e WALLET_PRIVATE_KEY= \
  -e OPENAI_API_KEY= -e NARRATIVE_OPENAI_ENABLED=false -e TELEGRAM_BOT_TOKEN= \
  -e TELEGRAM_CHAT_ID= -e ALERTS_ENABLED=false -e PUMP_API_KEY= -e COINGECKO_DEMO_API_KEY= \
  --entrypoint python "$image" -B -c "$entry" worker "${args[@]}"
