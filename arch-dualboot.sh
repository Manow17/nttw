#!/usr/bin/env bash
# NTTW Netboot - install Arch Linux NEXT TO Windows (dual boot).
#
# NTTW starts this automatically on the PC that network-boots "Arch Linux (keep Windows)"
# (through archiso's script= boot option). Safety rules:
#   * it only uses FREE (unpartitioned) space - made beforehand in Windows with "Shrink Volume";
#   * it never deletes, moves, resizes or formats an existing partition;
#   * it reuses the Windows EFI partition WITHOUT formatting it and leaves the Windows boot files alone;
#   * it changes nothing until you type YES, and stops if anything looks unusual.
set -Eeuo pipefail

SERVER='@@SERVER@@'          # filled in by NTTW when it serves this file
MIN_FREE_GIB=30              # Arch + KDE desktop + room for your files
ESP_MIN_FREE_MIB=10          # the boot menu (GRUB) needs a few MB on the EFI partition
STEP="starting"
CHANGED=0
NEWPART=""

say()    { printf '\n\e[1;36m%s\e[0m\n' "$*"; }
ok()     { printf '  \e[32m%s\e[0m\n' "$*"; }
warn()   { printf '  \e[33m%s\e[0m\n' "$*"; }
report() { curl -s -m 3 --get --data-urlencode "msg=$*" "$SERVER/report" >/dev/null 2>&1 || true; }

finish_prompt() {
    trap - ERR
    printf '\nPress Enter to turn this PC off (or Ctrl+C for a command line). '
    read -r _ || true
    poweroff
    exit 1
}
stop_here() {            # refuse - nothing has been changed
    printf '\n\e[1;31m%s\e[0m\n' "$*"
    printf '\n\e[1mNothing was changed on this PC.\e[0m\n'
    report "stopped, nothing changed: ${1%%$'\n'*}"
    finish_prompt
}
on_error() {
    local code=$?
    printf '\n\e[1;31mSomething went wrong while %s (error %s).\e[0m\n' "$STEP" "$code"
    if (( CHANGED )); then
        printf 'Windows was not touched. The new Arch partition %s is incomplete:\n' "${NEWPART:-(not created)}"
        printf 'run this installer again, or delete that partition in Windows Disk Management.\n'
        report "failed while $STEP (Windows untouched)"
    else
        printf '\n\e[1mNothing was changed on this PC.\e[0m\n'
        report "failed while $STEP (nothing changed)"
    fi
    finish_prompt
}
trap on_error ERR

clear || true
cat <<'EOF'

  NTTW Netboot - install Arch Linux next to Windows (dual boot)
  ============================================================
  Windows stays. Arch goes into the free space you made in Windows, and
  a menu at startup lets you choose Arch Linux or Windows.
  Nothing is changed until you type YES.
EOF
report "is checking for Windows and free space"

# ---------------------------------------------------------------------------- checks (read-only)
STEP="checking this PC"
[[ -d /sys/firmware/efi ]] || stop_here "This PC started in old BIOS (legacy) mode. Dual boot with Windows needs UEFI.
Turn on UEFI boot in the BIOS settings and network-boot again."

say "Looking for Windows ..."
mkdir -p /tmp/nttw-esp
candidates=()
while read -r disk dtype; do
    [[ "$dtype" == disk ]] || continue
    [[ "$(blkid -o value -s PTTYPE "$disk" 2>/dev/null || true)" == gpt ]] || continue
    while read -r part ptype; do
        [[ "${ptype,,}" == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b" ]] || continue     # EFI system partition
        if mount -o ro "$part" /tmp/nttw-esp 2>/dev/null; then
            [[ -f /tmp/nttw-esp/EFI/Microsoft/Boot/bootmgfw.efi ]] && candidates+=("$disk|$part")
            umount /tmp/nttw-esp
        fi
    done < <(lsblk -nrpo NAME,PARTTYPE "$disk" | awk 'NF == 2')
done < <(lsblk -dnrpo NAME,TYPE)

(( ${#candidates[@]} > 0 )) || stop_here "No Windows found on this PC (no Windows boot files on an EFI partition).
For a PC without Windows, turn off \"Keep Windows\" in NTTW and use normal Arch."
(( ${#candidates[@]} == 1 )) || stop_here "Windows was found on more than one disk or EFI partition.
To stay safe this installer only handles one; use archinstall instead."
IFS='|' read -r DISK ESP <<< "${candidates[0]}"
DISK_DESC="$(lsblk -dno MODEL,SIZE "$DISK" | xargs)"
ok "Windows found on $DISK ($DISK_DESC)"

BITLOCKER=0
if lsblk -nrpo FSTYPE "$DISK" | grep -qi bitlocker; then
    BITLOCKER=1
    warn "Windows is encrypted with BitLocker. Windows may ask for its recovery key once"
    warn "after this. Have it ready (see aka.ms/myrecoverykey on another device)."
fi

say "Looking for free space ..."
SS=$(blockdev --getss "$DISK")
# A partition that an earlier, interrupted run of this installer created ("Arch Linux", Linux root type)
# may be reused - otherwise a failed attempt would leave no free space for a second try.
LINUX_ROOT_TYPE="4f68bce3-e8cd-4db1-96e7-fbcaf984b709"
earlier=()
while read -r part ptype; do
    [[ "$ptype" == part ]] || continue
    [[ "$(lsblk -dno PARTTYPE "$part" 2>/dev/null | tr 'A-F' 'a-f' | tr -d ' ')" == "$LINUX_ROOT_TYPE" ]] || continue
    [[ "$(lsblk -dno PARTLABEL "$part" 2>/dev/null | sed 's/^ *//; s/ *$//')" == "Arch Linux" ]] || continue
    earlier+=("$part")
done < <(lsblk -nrpo NAME,TYPE "$DISK")
REUSE=""
if (( ${#earlier[@]} == 1 )); then
    REUSE="${earlier[0]}"
    FREE_GIB=$(( $(blockdev --getsize64 "$REUSE") / 1073741824 ))
    warn "Found the partition \"Arch Linux\" ($REUSE, ${FREE_GIB} GB) from an earlier attempt."
    warn "It will be erased and used again; nothing else changes."
else
    best_start=0; best_end=0; best_size=0
    while IFS=: read -r _num start end size kind _rest; do
        [[ "$kind" == "free;" ]] || continue
        s=${start%s}; e=${end%s}; z=${size%s}
        if (( z > best_size )); then best_start=$s; best_end=$e; best_size=$z; fi
    done < <(parted -sm "$DISK" unit s print free | tail -n +3)
    FREE_GIB=$(( best_size * SS / 1073741824 ))
    (( FREE_GIB >= MIN_FREE_GIB )) || stop_here "Not enough free space: the largest free space on the Windows disk is ${FREE_GIB} GB.
Arch needs at least ${MIN_FREE_GIB} GB. Make room in Windows first: open Disk Management,
right-click C:, choose \"Shrink Volume\", enter 50000 and click Shrink. Then network-boot again."
    ok "Free space: ${FREE_GIB} GB - only this space will be used"
fi

mount -o ro "$ESP" /tmp/nttw-esp
ESP_FREE_MIB=$(df --output=avail -B1M /tmp/nttw-esp | tail -1 | tr -d ' ')
umount /tmp/nttw-esp
(( ESP_FREE_MIB >= ESP_MIN_FREE_MIB )) || stop_here "The Windows EFI partition has only ${ESP_FREE_MIB} MB free; the startup menu needs ${ESP_MIN_FREE_MIB} MB."
ok "EFI partition $ESP has room for the startup menu (${ESP_FREE_MIB} MB free)"

say "Checking the internet connection ..."
STEP="checking the internet connection"
have_internet() { ping -c1 -W3 archlinux.org >/dev/null 2>&1; }
SSID=""; WPASS=""
for _ in $(seq 1 10); do have_internet && break; sleep 2; done
if ! have_internet; then
    # e.g. a cable straight from the NTTW PC: no internet on it, so use this PC's Wi-Fi instead.
    WIFI=""
    for d in /sys/class/net/*; do
        if [[ -d "$d/wireless" ]]; then WIFI="${d##*/}"; break; fi
    done
    [[ -n "$WIFI" ]] || stop_here "No internet over the cable, and no Wi-Fi adapter was found.
Arch downloads its programs while installing. Connect this PC's cable to your router and network-boot again."
    warn "No internet over the cable - let's use Wi-Fi for the downloads."
    rfkill unblock wifi 2>/dev/null || true
    systemctl start iwd 2>/dev/null || true
    sleep 2
    for attempt in 1 2 3; do
        iwctl station "$WIFI" scan >/dev/null 2>&1 || true
        sleep 4
        printf '\n  Wi-Fi networks nearby:\n'
        iwctl station "$WIFI" get-networks 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' || true
        read -rp "  Wi-Fi name (exactly as shown): " SSID
        read -rsp "  Wi-Fi password: " WPASS; echo
        if iwctl --passphrase "$WPASS" station "$WIFI" connect "$SSID" >/dev/null 2>&1; then
            for _ in $(seq 1 15); do have_internet && break; sleep 2; done
            have_internet && break
        fi
        warn "Could not get online with \"$SSID\". Check the name and the password (attempt $attempt of 3)."
    done
    have_internet || stop_here "Still no internet over Wi-Fi. Arch downloads its programs while installing."
    ok "Connected to Wi-Fi \"$SSID\""
fi
ok "Internet works"

# ---------------------------------------------------------------------------- questions
STEP="asking questions"
say "A few questions"
while :; do
    read -rp "  Name for your user account (lowercase, e.g. alex): " USERNAME
    [[ "$USERNAME" =~ ^[a-z_][a-z0-9_-]{0,31}$ && "$USERNAME" != root ]] && break
    warn "Use lowercase letters, digits, - or _, starting with a letter."
done
while :; do
    read -rsp "  Password: " PW1; echo
    read -rsp "  Same password again: " PW2; echo
    [[ -n "$PW1" && "$PW1" == "$PW2" ]] && break
    warn "The passwords were empty or did not match. Try again."
done
read -rp "  Computer name [arch]: " HOSTNAME_NEW
HOSTNAME_NEW=${HOSTNAME_NEW:-arch}
[[ "$HOSTNAME_NEW" =~ ^[A-Za-z0-9-]{1,63}$ ]] || HOSTNAME_NEW=arch
while :; do
    read -rp "  Time zone, e.g. Europe/London or America/New_York [UTC]: " TZONE
    TZONE=${TZONE:-UTC}
    [[ "$TZONE" != *..* && -f "/usr/share/zoneinfo/$TZONE" ]] && break
    warn "Unknown time zone. Examples: Europe/Berlin, Europe/Amsterdam, America/Chicago, Asia/Tokyo."
done

# ---------------------------------------------------------------------------- confirm
echo
lsblk -o NAME,SIZE,FSTYPE,LABEL "$DISK"
if [[ -n "$REUSE" ]]; then WHERE="$REUSE from the earlier attempt (erased)"; else WHERE="in the free space"; fi
cat <<EOF

  This is what will happen:
    Disk:            $DISK  ($DISK_DESC)
    Kept as it is:   every partition above, including Windows${REUSE:+ (except $REUSE)}
    Arch partition:  ${FREE_GIB} GB, ${WHERE} -> Arch Linux with the KDE desktop
    Startup menu:    added to the EFI partition $ESP (it is NOT formatted)
    User:            $USERNAME     Computer name: $HOSTNAME_NEW     Time zone: $TZONE
  It downloads about 2 GB and takes 10 to 30 minutes.
EOF
read -rp $'\n  Type YES to install, or anything else to stop: ' ANSWER
[[ "$ANSWER" == "YES" ]] || stop_here "You did not type YES."

# ---------------------------------------------------------------------------- install
report "is installing Arch Linux next to Windows"
STEP="saving a copy of the partition table"
sgdisk --backup=/tmp/partition-table-before-arch.bin "$DISK" >/dev/null
before="$(lsblk -nrpo NAME "$DISK" | sort)"

CHANGED=1
if [[ -n "$REUSE" ]]; then
    NEWPART="$REUSE"
    ok "Reusing $NEWPART"
else
    STEP="creating the Arch partition in the free space"
    sgdisk -n "0:${best_start}:${best_end}" -t 0:8304 -c "0:Arch Linux" "$DISK" >/dev/null
    partprobe "$DISK" 2>/dev/null || true
    udevadm settle
    NEWPART="$(comm -13 <(echo "$before") <(lsblk -nrpo NAME "$DISK" | sort))"
    STEP="finding the new partition"
    [[ -n "$NEWPART" && "$(wc -l <<< "$NEWPART")" -eq 1 && -b "$NEWPART" ]]
    ok "Created $NEWPART"
fi

STEP="formatting the new Arch partition"
# The freed space may still hold old file-system signatures (e.g. NTFS from before "Shrink
# Volume"). Wipe them from the NEW partition only, so nothing mistakes it for the old one.
wipefs -a -q "$NEWPART"
mkfs.ext4 -q -F -L "Arch Linux" "$NEWPART"
mount -t ext4 "$NEWPART" /mnt
mkdir -p /mnt/boot/efi
mount "$ESP" /mnt/boot/efi
mkdir -p /mnt/boot/efi/NTTW
cp /tmp/partition-table-before-arch.bin /mnt/boot/efi/NTTW/

STEP="downloading and installing Arch Linux"
say "Installing Arch Linux with the KDE desktop (downloads about 2 GB) ..."
while [[ "$(systemctl is-active pacman-init.service || true)" != active ]]; do sleep 2; done
mkdir -p /mnt/etc
echo 'KEYMAP=us' > /mnt/etc/vconsole.conf      # before pacstrap, so the first initramfs has it
PKGS=(base linux linux-firmware intel-ucode amd-ucode sof-firmware networkmanager sudo grub efibootmgr
      ntfs-3g plasma-desktop sddm konsole dolphin firefox plasma-nm plasma-pa kscreen powerdevil
      bluez bluez-utils bluedevil pipewire pipewire-pulse wireplumber noto-fonts)
if ! pacstrap -K /mnt "${PKGS[@]}"; then
    warn "Download problem - trying once more ..."
    pacstrap -K /mnt "${PKGS[@]}"
fi
genfstab -U /mnt >> /mnt/etc/fstab

STEP="setting up the new system"
report "is setting up Arch Linux"
ln -sf "/usr/share/zoneinfo/$TZONE" /mnt/etc/localtime
printf '0.0 0 0.0\n0\nLOCAL\n' > /mnt/etc/adjtime      # Windows keeps the hardware clock in local time
sed -i 's/^#en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /mnt/etc/locale.gen
arch-chroot /mnt locale-gen >/dev/null
echo 'LANG=en_US.UTF-8' > /mnt/etc/locale.conf
echo "$HOSTNAME_NEW" > /mnt/etc/hostname
arch-chroot /mnt useradd -m -G wheel -s /bin/bash "$USERNAME"
printf '%s:%s\n' "$USERNAME" "$PW1" | arch-chroot /mnt chpasswd
unset PW1 PW2
arch-chroot /mnt passwd -l root >/dev/null
echo '%wheel ALL=(ALL:ALL) ALL' > /mnt/etc/sudoers.d/10-wheel
chmod 440 /mnt/etc/sudoers.d/10-wheel
arch-chroot /mnt systemctl enable NetworkManager sddm bluetooth >/dev/null 2>&1
if [[ -n "$SSID" ]]; then
    # Remember the Wi-Fi used for the install, so the new Arch is online without a cable.
    mkdir -p /mnt/etc/NetworkManager/system-connections
    cat > /mnt/etc/NetworkManager/system-connections/install-wifi.nmconnection <<EOF
[connection]
id=$SSID
type=wifi

[wifi]
mode=infrastructure
ssid=$SSID

[wifi-security]
key-mgmt=wpa-psk
psk=$WPASS

[ipv4]
method=auto

[ipv6]
method=auto
EOF
    chmod 600 /mnt/etc/NetworkManager/system-connections/install-wifi.nmconnection
fi
unset WPASS

STEP="adding the startup menu"
ESP_UUID="$(blkid -o value -s UUID "$ESP")"
sed -i 's/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=10/' /mnt/etc/default/grub
# Newer GRUB lists every firmware boot entry ("UiApp (EFI BootNext)", "UEFI PXEv4", ...). Keep the
# menu to what people expect: Arch Linux and Windows.
echo 'GRUB_DISABLE_BOOTNEXT=true' >> /mnt/etc/default/grub
# Remember the last choice, so Windows updates that restart several times land back in Windows.
sed -i 's/^GRUB_DEFAULT=.*/GRUB_DEFAULT=saved/' /mnt/etc/default/grub
echo 'GRUB_SAVEDEFAULT=true' >> /mnt/etc/default/grub
cat >> /mnt/etc/grub.d/40_custom <<EOF
menuentry 'Windows' --class windows --class os {
    savedefault
    insmod part_gpt
    insmod fat
    search --no-floppy --fs-uuid --set=root $ESP_UUID
    chainloader /EFI/Microsoft/Boot/bootmgfw.efi
}
EOF
# --bootloader-id puts GRUB in EFI/Arch; without --removable it never touches EFI/Boot or EFI/Microsoft.
arch-chroot /mnt grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=Arch >/dev/null 2>&1
arch-chroot /mnt grub-mkconfig -o /boot/grub/grub.cfg >/dev/null 2>&1
grep -q "menuentry 'Windows'" /mnt/boot/grub/grub.cfg
grep -q "menuentry 'Arch Linux'" /mnt/boot/grub/grub.cfg
[[ -f /mnt/boot/efi/EFI/Microsoft/Boot/bootmgfw.efi ]]

sync
umount -R /mnt
trap - ERR
report "finished: Arch Linux is installed next to Windows"
cat <<EOF

  Done! Arch Linux is installed next to Windows.

  After the restart a menu shows for 10 seconds:
     Arch Linux   (starts by itself the first time)
     Windows
  It remembers your last choice, so Windows updates return to Windows.
  Log in to Arch as "$USERNAME".

  If the PC starts Windows directly instead, open its BIOS boot settings
  and move "Arch" to the top.
EOF
read -rp $'\n  Press Enter to restart. ' _ || true
reboot
