From ArchWiki

Related articles

- [Solid state drive/NVMe](https://en.wikipedia.org/title/Solid_state_drive/NVMe "Solid state drive/NVMe")
- [Solid state drive/Memory cell clearing](https://en.wikipedia.org/title/Solid_state_drive/Memory_cell_clearing "Solid state drive/Memory cell clearing")
- [Benchmarking/Data storage devices](https://en.wikipedia.org/title/Benchmarking/Data_storage_devices "Benchmarking/Data storage devices")
- [Improving performance#Storage devices](https://en.wikipedia.org/title/Improving_performance#Storage_devices "Improving performance")

This article covers special topics for operating [solid state drives](https://en.wikipedia.org/wiki/Solid-state_drive "wikipedia:Solid-state drive") (SSDs) and other flash-memory based storage devices.

If you want to partition an SSD for a specific purpose, it may be useful to consider the [List of file systems optimized for flash memory](https://en.wikipedia.org/wiki/List_of_file_systems#File_systems_optimized_for_flash_memory.2C_solid_state_media "wikipedia:List of file systems").

For general usage, simply choose your preferred [file system](https://en.wikipedia.org/title/File_system "File system") and enable #TRIM.

## Usage

### TRIM

Compared to hard drives, where deleting a file is only handled at the file system level[[1]](https://www.redhat.com/sysadmin/linux-delete-file-rm), SSDs benefit from informing the disk controller when blocks of memory are free to be reused. Since the flash cells they are made of are worn out a little with each write operation, the disk controllers use algorithms to share the write operations on all the cells: this process is called [wear leveling](https://en.wikipedia.org/wiki/Wear_leveling "wikipedia:Wear leveling"). Without the NVMe [DEALLOCATE](https://en.wikipedia.org/wiki/Trim_(computing)#NVM_Express "wikipedia:Trim (computing)"), SAS [UNMAP](https://en.wikipedia.org/wiki/Trim_(computing)#SCSI "wikipedia:Trim (computing)") or [ATA\_TRIM](https://en.wikipedia.org/wiki/ATA_TRIM "wikipedia:ATA TRIM") command (supported by most SSDs), the disk controller takes more time to do a write operation as soon as there is no empty memory blocks, as it has to shuffle data around to erase a cell before writing to it (see [Wikipedia:Write amplification](https://en.wikipedia.org/wiki/Write_amplification "wikipedia:Write amplification")): a [TechSpot benchmark](https://www.techspot.com/review/737-ocz-vector-150-ssd/page9.html) shows the performance impact before and after filling an SSD with data.

**Note** If you want to use TRIM, use **either** periodic TRIM or continuous TRIM. Continuous TRIM is **not** the most preferred way to issue TRIM commands among the Linux community. For example, Ubuntu enables periodic TRIM by default [[2]](https://askubuntu.com/questions/1034169/is-trim-enabled-on-my-ubuntu-18-04-installation), Debian does not recommend using [continuous TRIM](https://wiki.debian.org/SSDOptimization#Mounting_SSD_filesystems "debian:SSDOptimization") and Red Hat recommends using periodic TRIM over using continuous TRIM if feasible [[3]](https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/9/html/managing_file_systems/discarding-unused-blocks_managing-file-systems).

Indicative overview of TRIM support by different [file systems](https://en.wikipedia.org/title/File_systems "File systems")

| File system | Continuous TRIM   (`discard` option) | Periodic TRIM   (*fstrim*) | References  and notes |
| --- | --- | --- | --- |
| [Bcachefs](https://en.wikipedia.org/title/Bcachefs "Bcachefs") | Yes | No |  |
| [Btrfs](https://en.wikipedia.org/title/Btrfs "Btrfs") | Yes | Yes | Asynchronous discard is [enabled](https://en.wikipedia.org/title/Btrfs#SSD_TRIM "Btrfs") by default since kernel 6.2. |
| [exFAT](https://en.wikipedia.org/wiki/exFAT "wikipedia:exFAT") | Yes | Yes | *fstrim* is supported since kernel 5.13, [[4]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit?id=654762df2ec7d61b05acc788afbffaba52d658fe) |
| [ext3](https://en.wikipedia.org/title/Ext3 "Ext3") | Yes | Yes |  |
| [ext4](https://en.wikipedia.org/title/Ext4 "Ext4") | Yes | Yes | "discard, nodiscard(\*)" in [[5]](https://docs.kernel.org/admin-guide/ext4.html?highlight=discard,%20nodiscard(*)#options) |
| [F2FS](https://en.wikipedia.org/title/F2FS "F2FS") | Yes | Yes |  |
| [JFS](https://en.wikipedia.org/title/JFS "JFS") | Yes | Yes | [[6]](https://www.phoronix.com/scan.php?page=news_item&px=MTE5ODY) |
| [NILFS2](https://en.wikipedia.org/wiki/NILFS "wikipedia:NILFS") | Yes | Yes |  |
| [NTFS](https://en.wikipedia.org/title/NTFS "NTFS") | Yes | Yes | The [ntfs](https://docs.kernel.org/filesystems/ntfs.html) kernel driver. |
| Yes | No | The [ntfs3](https://docs.kernel.org/filesystems/ntfs3.html) kernel driver. |
| No | Yes | The [NTFS-3G](https://en.wikipedia.org/title/NTFS-3G "NTFS-3G") FUSE driver. |
| [VFAT](https://en.wikipedia.org/title/VFAT "VFAT") | Yes | Yes | *fstrim* is supported since kernel 4.19, [[7]](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=f663b5b38fffeb31841f8bfaf0ef87a445b0ffee) |
| [XFS](https://en.wikipedia.org/title/XFS "XFS") | Yes | Yes | [[8]](https://xfs.org/index.php/FITRIM/discard) |
| [Swap](https://en.wikipedia.org/title/Swap "Swap") | Yes | No | Not technically a "file system", but TRIM is still relevant. The "once" option provides scheduled trimming at startup. See [swapon(8)](https://man.archlinux.org/man/swapon.8). |

**Warning** Users need to be certain that their SSD supports TRIM before attempting to use it. Data loss can occur otherwise!

To verify TRIM support, run:

```
$ lsblk --discard
```

And check the values of DISC-GRAN (discard granularity) and DISC-MAX (discard max bytes) columns. Non-zero values indicate TRIM support.

For SATA SSDs only, the [hdparm](https://archlinux.org/packages/?name=hdparm) package can detect TRIM support via `hdparm -I /dev/sda | grep TRIM` as the [root user](https://en.wikipedia.org/title/Root_user "Root user"). `hdparm` does however not support NVMe SSDs.

#### Periodic TRIM

The [util-linux](https://archlinux.org/packages/?name=util-linux) package provides `fstrim.service` and `fstrim.timer` [systemd](https://en.wikipedia.org/title/Systemd "Systemd") unit files. [Enabling](https://en.wikipedia.org/title/Enabling "Enabling") the timer will activate the service weekly. The service executes [fstrim(8)](https://man.archlinux.org/man/fstrim.8) on all mounted file systems on devices that support the *discard* operation.

The timer relies on the timestamp of `/var/lib/systemd/timers/stamp-fstrim.timer` (which it will create upon first invocation) to know whether a week has elapsed since it last ran. Therefore there is no need to worry about too frequent invocations, in an *anacron*-like fashion.

To query the units activity and status, see [journalctl](https://en.wikipedia.org/title/Journalctl "Journalctl"). To change the periodicity of the timer or the command run, [edit](https://en.wikipedia.org/title/Edit "Edit") the provided unit files.

#### Continuous TRIM

Instead of issuing TRIM commands once in a while (by default once a week if using `fstrim.timer`), it is also possible to issue TRIM commands each time files are deleted instead. The latter is known as the continuous TRIM.

**Warning** Before [SATA 3.1](https://en.wikipedia.org/wiki/Serial_ATA#SATA_revision_3.1 "wikipedia:Serial ATA") all TRIM commands were non-queued, so continuous trimming would produce frequent system freezes. In this case, applying #Periodic TRIM less often is better alternative. Similar issue holds also for a number of devices, see the `__ata_dev_quirks` entries with `ATA_QUIRK_NO_NCQ_TRIM` in [Linux source code](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/drivers/ata/libata-core.c), for which queued TRIM command execution was blacklisted due to serious data corruption. In such case, depending on the device, the system may be forced to send non-queued TRIM commands the SSD instead of queued TRIM. See [Wikipedia:Trim\_(computing)#Disadvantages](https://en.wikipedia.org/wiki/Trim_(computing)#Disadvantages "wikipedia:Trim (computing)") for details.

Using the `discard` option for a mount in `/etc/fstab` enables continuous TRIM in device operations. For example:

```
/dev/disk/by-designator/root  /  ext4  defaults,discard  0 1
```

**Note** Specifying the discard mount option in `/etc/fstab` does not work with an XFS `/` partition. According to [this thread](https://bbs.archlinux.org/viewtopic.php?id=143254), it has to be set using the `rootflags=discard` [kernel parameter](https://en.wikipedia.org/title/Kernel_parameter "Kernel parameter").

On the ext4 file system, the `discard` flag can also be set as a [default mount option](https://en.wikipedia.org/title/Access_Control_Lists#Enable_ACL "Access Control Lists") using *tune2fs*:

```
# tune2fs -o discard /dev/sdXY
```

Using the default mount options instead of an entry in `/etc/fstab` is particularly useful for external drives, because such partition will be mounted with the default options also on other machines. This way, there is no need to edit `/etc/fstab` on every machine.

**Note** The default mount options are not listed in `/proc/mounts`.

#### Trim an entire device

If you want to trim your entire SSD at once, *e.g.* for a new install or if you want to sell the drive, you can use the [blkdiscard](https://en.wikipedia.org/title/Solid_state_drive/Memory_cell_clearing#Common_method_with_blkdiscard "Solid state drive/Memory cell clearing") command.

#### Trim unpartitioned space

[fdisk](https://en.wikipedia.org/title/Fdisk "Fdisk") can trim only the free space sectors between partitions so that those sectors may be reused for wear levelling. Use the `T` command, and press `f` at the prompt that follows.

Or use the `--discard-free` option in *sfdisk*:

```
# sfdisk --discard-free /dev/sdX
```

#### LVM

TRIM requests that get passed from the file system to the logical volume are automatically passed to the physical volume(s). No additional configuration is necessary.

#### dm-crypt

**Warning** dm-crypt supports passing through discard requests to the underlying block device. This may or may not improve performance on SSD storage [[9]](https://lore.kernel.org/linux-raid/508FA2C6.2050800@hesbynett.no/), but has security implications, so it is not enabled by default.

#### swap

To enable discard for swap space, either add the `discard` option to a swap device's entry in [fstab](https://en.wikipedia.org/title/Fstab "Fstab") or pass `--discard` when calling `swapon`.

Discard is *not* automatically enabled for swap partitions when using [GPT partition automounting](https://en.wikipedia.org/title/Systemd#GPT_partition_automounting "Systemd").

### Maximizing performance

Follow the tips in [Improving performance#Storage devices](https://en.wikipedia.org/title/Improving_performance#Storage_devices "Improving performance") to maximize the performance of your drives.

#### SSD memory cell clearing

On occasion, users may wish to completely reset an SSD's cells to the same virgin state they were at the time the device was installed, thus restoring it to its [factory default write performance](https://www.anandtech.com/show/2738/8). Write performance is known to degrade over time even on SSDs with native TRIM support: TRIM only safeguards against file deletes, not replacements such as an incremental save.

### Security

#### Frozen mode

Some motherboard firmware issue a ATA SECURITY FREEZE LOCK command to SATA devices on initialization, setting the drive to frozen mode which transitions it to SEC2 state (security disabled, not locked, frozen). Likewise some SSD (and HDD) are set to this state in the factory already. This can be seen in [hdparm](https://en.wikipedia.org/title/Hdparm "Hdparm") and [smartctl](https://en.wikipedia.org/title/Smartctl "Smartctl") output:

```
# hdparm -I /dev/sda
```

```
Security:

##### Setting the SATA SSD state to frozen mode after waking up from sleep

When waking up from S3 sleep, the SATA SSD will most likely have reverted to SEC1 state (security disabled, not locked, not frozen), leaving it vulnerable to ATA SECURITY ERASE UNIT commands like those described in [/Memory cell clearing](https://en.wikipedia.org/title/Solid_state_drive/Memory_cell_clearing "Solid state drive/Memory cell clearing").

#### Hardware encryption

As noted in #Frozen mode, setting a password for a storage device (SSD/HDD) in the BIOS may also initialize the hardware encryption of devices supporting it. If the device also conforms to the OPAL standard, this may also be achieved without a respective BIOS feature to set the passphrase. See [Self-encrypting drives](https://en.wikipedia.org/title/Self-encrypting_drives "Self-encrypting drives").

## Troubleshooting

It is possible that the issue you are encountering is a firmware bug which is not Linux specific, so before trying to troubleshoot an issue affecting the SSD device, you should first check if updates are available for:

- The SSD's firmware
- The [motherboard's BIOS/UEFI firmware](https://en.wikipedia.org/title/Flashing_BIOS_from_Linux "Flashing BIOS from Linux")

### Resolving NCQ errors

Some SSDs and SATA chipsets do not work properly with Linux Native Command Queueing (NCQ). The tell-tale errors in the [journal](https://en.wikipedia.org/title/Journal "Journal") look like:

```
ata9: exception Emask 0x0 SAct 0xf SErr 0x0 action 0x10 frozen
ata9.00: failed command: READ FPDMA QUEUED
ata9.00: cmd 60/04:00:d4:82:85/00:00:1f:00:00/40 tag 0 ncq 2048 in
res 40/00:18:d3:82:85/00:00:1f:00:00/40 Emask 0x4 (timeout)
```

### Resolving SATA power management related errors

Some SSDs (e.g. Transcend MTS400 or Crucial M550 SSDs) are failing with certain SATA controllers when [SATA Active Link Power Management (ALPM)](https://en.wikipedia.org/wiki/Aggressive_Link_Power_Management "wikipedia:Aggressive Link Power Management"), is enabled.

### External SSD with TRIM support

![](https://en.wikipedia.org/images/5/53/Tango-edit-clear.svg)**This article or section needs language, wiki syntax or style improvements. See [Help:Style](https://en.wikipedia.org/title/Help:Style "Help:Style") for reference.**

#### Booting via encrypted external SSD

Further to above steps, if you are booting your system via the external SSD with an encrypted root partition, then you must perform additional steps to allow TRIM for the unmap provisioning mode at boot time.

## Firmware

If supported by the device vendor, it is recommended to update firmware using the [fwupd](https://en.wikipedia.org/title/Fwupd "Fwupd") utility.

To check your current firmware version:

```
# smartctl -i /dev/ssd_device
```

### ADATA

Updating SSD firmware under Linux is not supported by ADATA. A Windows-only utility called SSD ToolBox is provided by ADATA through their [support page](https://www.adata.com/en/support/consumer?tab=downloads&download=driver) and through their ADATA XPG [support page](https://www.xpg.com/en/support/xpg?tab=downloads&download=driver) to monitor, TRIM, benchmark and update ADATA SSD firmware.

### Crucial

Crucial provides an option for updating the firmware with an ISO image. These images can be found after selecting the product on their [SSD support page](https://www.crucial.com/usa/en/support-ssd) and downloading the "Manual Boot File."

### Intel

Intel has a Linux live system based [Firmware Update Tool](https://downloadcenter.intel.com/download/18363) for operating systems that are not compatible with its Windows [Intel® Memory and Storage Tool (GUI)](https://downloadcenter.intel.com/download/30380/) software.

### Kingston

KFU tool is available for the Sandforce based drives, [kingston\_fw\_updater](https://aur.archlinux.org/packages/kingston_fw_updater/)AUR.

### Mushkin

The lesser known Mushkin brand solid state drives also use Sandforce controllers, and have a Linux utility (nearly identical to Kingston's) to update the firmware.

### OCZ

OCZ has a [Command Line Online Update Tool (CLOUT)](https://www.ocz.com/us/download/clout) available for Linux. The existing packages are [ocz-ssd-utility](https://aur.archlinux.org/packages/ocz-ssd-utility/)AUR, [ocztoolbox](https://aur.archlinux.org/packages/ocztoolbox/)AUR and [oczclout](https://aur.archlinux.org/packages/oczclout/)AUR.

### Samsung

#### Update under Linux

The SSD firmware can be updated natively (without making a bootable USB stick) as shown below. First visit the [Samsung downloads page](https://www.samsung.com/semiconductor/minisite/ssd/download/tools), go to the "Samsung SSD Firmware" section, and download the latest firmware for your SSD—it should be an ISO image.

**Note** Some ISO images will lack the `initrd` Linux image mentioned below. See #Older SSDs instead.

##### Older SSDs

Some of the SSD firmware ISO images contain a FreeDOS image instead of an `initrd` Linux image, so the steps needed to update the SSD firmware differ from above. The following table lists these SSDs (and relevant paths):

| SSD model | FreeDOS image path | Firmware package path |
| --- | --- | --- |
| 470, 830 | `BTDSK.IMG` | `SSR/` |
| 840 | `isolinux/btdsk.img` | `samsung/DSRD/` |
| 840 EVO (mSATA), Pro | `ISOLINUX/BTDSK.IMG` |

### SanDisk

SanDisk makes ISO firmware images to allow SSD firmware update on operating systems that are unsupported by their SanDisk SSD Toolkit.

One must choose the firmware for the correct *SSD model*, **and** the correct *capacity* that it has (e.g. 60GB, **or** 256GB). After burning the ISO firmware image, simply restart the PC to boot with the newly created CD/DVD boot disk (may work from a USB stick).

#### OEM drives with a Windows-only updater

Some OEM drives (e.g. the SanDisk X400 shipped by Dell, update package *HV8F3*) have no ISO image, only the Windows *SanDisk SSD Updater*. The updater does not run in Windows PE (its interface needs the Internet Explorer engine) nor in [Wine](https://en.wikipedia.org/title/Wine "Wine").

## See also

- [Discussion on Reddit about installing Arch on an SSD](https://www.reddit.com/r/archlinux/comments/rkwjm/what_should_i_keep_in_mind_when_installing_on_ssd/)
- [Re: Varying Leafsize and Nodesize in Btrfs](https://lore.kernel.org/linux-btrfs/20120830215008.GB2879@localhost.localdomain/)
- [Re: SSD alignment and Btrfs sector size](https://lore.kernel.org/linux-btrfs/5052700D.4020003@gmail.com/)
