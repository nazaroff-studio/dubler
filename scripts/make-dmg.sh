#!/bin/zsh
# Release disk image: dist/Dubler.dmg (the name the download link uses), a copy with the version in its
# name, and SHA256SUMS.txt. The image holds Dubler.app (helper, server and scripts inside) and the Chrome
# extension folder to load with "Load unpacked".   Usage: scripts/make-dmg.sh
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION=$(cat VERSION)
macapp/build.sh release
APP=macapp/build/Dubler.app
codesign --verify --deep --strict "$APP"
STAGE=macapp/build/dmg
rm -rf "$STAGE" dist && mkdir -p "$STAGE" dist
ditto "$APP" "$STAGE/Dubler.app"
ln -s /Applications "$STAGE/Applications"
ditto extension "$STAGE/Chrome extension"
cat > "$STAGE/Read me — Прочтите.txt" <<'TXT'
Dubler — Russian voice-over for English videos, on your own GPU server or on this Mac.

1. Drag Dubler to Applications and open it (first launch: System Settings → Privacy & Security → Open Anyway).
2. In the Dubler menu choose where the models run: "GPU server" (enter your SSH host) or "This Mac"
   (press "Install the models"). Setup of the GPU server: https://github.com/nazaroff-studio/dubler#gpu-server
3. Chrome: chrome://extensions → Developer mode → Load unpacked → the "Chrome extension" folder
   (copy it somewhere permanent first, e.g. ~/Applications/Dubler extension).
4. Open a YouTube video and press RU in the player.

Dubler — русский закадровый дубляж англоязычных видео на вашем GPU-сервере или прямо на этом Mac.

1. Перетащите Dubler в «Программы» и откройте (первый запуск: Системные настройки → Конфиденциальность
   и безопасность → «Всё равно открыть»).
2. В меню Dubler выберите, где работают модели: «GPU-сервер» (укажите SSH-хост) или «Этот Mac»
   (нажмите «Установить модели»). Настройка сервера: https://github.com/nazaroff-studio/dubler/blob/main/README.ru.md
3. Chrome: chrome://extensions → «Режим разработчика» → «Загрузить распакованное» → папка «Chrome extension»
   (сначала скопируйте её в постоянное место).
4. Откройте видео на YouTube и нажмите RU в плеере.
TXT
hdiutil create -volname "Dubler $VERSION" -srcfolder "$STAGE" -fs HFS+ -format UDZO -imagekey zlib-level=9 -ov -quiet dist/Dubler.dmg
hdiutil verify -quiet dist/Dubler.dmg
cp dist/Dubler.dmg "dist/Dubler-$VERSION.dmg"
(cd dist && shasum -a 256 Dubler.dmg "Dubler-$VERSION.dmg" > SHA256SUMS.txt)
ls -la dist
