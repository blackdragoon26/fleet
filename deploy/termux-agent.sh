# Run from Termux with sh after setting COLLECTOR_URL and FLEET_TOKEN.
exec python3 -u "$(dirname "$0")/../agent.py"
