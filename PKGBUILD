# Maintainer: Igor Chebotar <giborg@inbox.ru>
pkgname=gigadict
pkgver=0.0.2
pkgrel=1
pkgdesc="Offline voice input with GigaAM-v4 (INT8 ONNX)"
arch=('x86_64')
url="https://github.com/igorch-dev/GigaDict"
license=('MIT')
depends=(
  'glibc'
  'zlib'
  'portaudio'
  'libx11'
  'libxext'
  'libxft'
  'fontconfig'
  'libnotify'
  'polkit'
  'wl-clipboard'
  'xclip'
  'pacman'
)
optdepends=(
  'ydotool: direct keyboard injection through /dev/uinput'
  'xdotool: X11 fallback injection'
  'wtype: Wayland fallback injection'
  'zenity: update dialogs'
  'kdialog: update dialogs'
  'xdg-utils: open logs and release pages'
)
conflicts=('gigadict-bin' 'gigadict-git')
options=('!strip' '!debug')
install=installer/arch/gigadict.install
source=(
  "GigaDict-linux-x64.tar.gz::${url}/releases/download/v${pkgver}/GigaDict-linux-x64.tar.gz"
)
sha256sums=('SKIP')

package() {
  install -d \
    "$pkgdir/opt/gigadict" \
    "$pkgdir/usr/bin" \
    "$pkgdir/usr/share/applications" \
    "$pkgdir/usr/share/icons/hicolor/256x256/apps" \
    "$pkgdir/usr/share/doc/gigadict" \
    "$pkgdir/usr/lib/udev/rules.d"

  cp -a "$srcdir/GigaDict/." "$pkgdir/opt/gigadict/"
  chmod 755 "$pkgdir/opt/gigadict/GigaDict"
  ln -s /opt/gigadict/GigaDict "$pkgdir/usr/bin/gigadict"

  install -Dm644 "$startdir/installer/gigadict.desktop" \
    "$pkgdir/usr/share/applications/gigadict.desktop"
  install -Dm644 "$startdir/assets/icon.png" \
    "$pkgdir/usr/share/icons/hicolor/256x256/apps/gigadict.png"
  install -Dm644 "$startdir/installer/udev/60-gigadict.rules" \
    "$pkgdir/usr/lib/udev/rules.d/60-gigadict.rules"
  install -Dm644 "$startdir/LICENSE" \
    "$pkgdir/usr/share/doc/gigadict/LICENSE"
}
