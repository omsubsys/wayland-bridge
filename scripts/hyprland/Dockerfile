# Arch Linux's Hyprland, the compositor Omarchy ships, rendering in software.
# The image and package snapshot are pinned; move both together.
# The archive is sometimes slow, so fetching is retried.
FROM archlinux:base-20261220.0.641360
RUN echo 'Server = https://archive.archlinux.org/repos/2026/12/20/$repo/os/$arch' > /etc/pacman.d/mirrorlist \
    && for attempt in 1 2 3; do \
        pacman -Syu --noconfirm --needed --disable-download-timeout hyprland foot wev mesa seatd python ttf-dejavu libxkbcommon \
            gtk3 gtk-layer-shell python-gobject python-cairo sdl3 && break; \
        [ "$attempt" = 3 ] && exit 1; \
        sleep 30; \
    done
