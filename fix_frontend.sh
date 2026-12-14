#!/bin/bash
echo "== 1. Backend (2020) =="
systemctl is-active davomat-web
curl -s -o /dev/null -w "API javobi: %{http_code}\n" http://127.0.0.1:2020/docs

echo; echo "== 2. Node =="
node -v || { echo "Node yo'q, o'rnatilmoqda..."; sudo apt install -y nodejs npm; }

echo; echo "== 3. Frontend build =="
cd frontend
[ -d node_modules ] || npm install
npm run build 2>&1 | tail -5
[ -f dist/index.html ] && echo "dist/index.html BOR" || { echo "XATO: dist yo'q, build o'tmadi"; exit 1; }

echo; echo "== 4. Fayllarni joylash =="
sudo mkdir -p /var/www/davomat
sudo rsync -a --delete dist/ /var/www/davomat/
ls /var/www/davomat | head -5

echo; echo "== 5. Caddy =="
sudo tee /etc/caddy/Caddyfile > /dev/null <<'CADDY'
:3005 {
  bind 127.0.0.1
  encode zstd gzip
  handle /api/* {
    reverse_proxy 127.0.0.1:2020
  }
  handle {
    root * /var/www/davomat
    try_files {path} /index.html
    file_server
  }
}
CADDY
sudo caddy validate --config /etc/caddy/Caddyfile 2>&1 | tail -2
sudo systemctl restart caddy
sleep 2
systemctl is-active caddy

echo; echo "== 6. Yakuniy tekshiruv =="
curl -s -o /dev/null -w "Sayt (3005): %{http_code}\n" http://127.0.0.1:3005/
curl -s -o /dev/null -w "API orqali sayt: %{http_code}\n" http://127.0.0.1:3005/api/openapi.json
sudo ss -ltnp | grep -E ':3005|:2020'
echo; echo "== 7. Kodda qattiq yozilgan manzillar =="
grep -rn -E "localhost|127\.0\.0\.1|:8090" src 2>/dev/null | head -5
