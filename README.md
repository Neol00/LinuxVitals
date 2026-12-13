# LinuxVitals CPU Monitoring and Control Application

<img src="icon/LinuxVitals-Icon-hi.png" alt="Sample Image" width="300" height="300">

LinuxVitals is a GUI application that allows you to monitor and control various aspects of the CPU and GPU on Linux systems.
This project is in early development so some things might not work as expected.

## Features

- **Real-time CPU Monitoring:** 
* Current CPU frequency per thread and average,
* Current CPU load per thread and average,
* Package temperature,
* Current selected governor

- **Processes:** a tree of running processes. The kernel's row (`kthreadd`) shows the memory the kernel uses (from `/proc/meminfo`: slab, vmalloc, page tables, kernel stacks and per-CPU memory; its threads have none of their own), and every zram device in use (a compressed RAM disk or swap) is listed under it with the RAM it really takes, how much it holds and its compression. Each process has an icon where a fitting one can be found, in this order: the application's own icon (installed applications and autostart entries), an icon of your theme named like the program (`bluetoothd` gets `bluetooth`), the icon of the program's package's applications, the icon most of your installed applications use among those matching its name, an icon for what its package or systemd unit description says it does (`xiccd`, "X color management daemon", gets `color`), and last the icon of the desktop it belongs to (Xfce, GNOME, KDE, ...). Package information is read from dpkg or pacman.

<table>
  <tr>
    <td align="center"><a href="images/LinuxVitals-Preview-2.png"><img src="images/LinuxVitals-Preview-2.png" alt="Monitor tab: per-thread CPU graphs" width="420"></a><br>Monitor: CPU threads</td>
    <td align="center"><a href="images/LinuxVitals-Preview.png"><img src="images/LinuxVitals-Preview.png" alt="Monitor tab: CPU information, memory and GPU" width="420"></a><br>Monitor: memory and GPU</td>
  </tr>
  <tr>
    <td align="center"><a href="images/LinuxVitals-Preview-3.png"><img src="images/LinuxVitals-Preview-3.png" alt="Control tab: CPU frequency, governor and GPU clock" width="420"></a><br>Control</td>
    <td align="center"><a href="images/LinuxVitals-Preview-4.png"><img src="images/LinuxVitals-Preview-4.png" alt="Processes tab with application icons" width="420"></a><br>Processes</td>
  </tr>
</table>

- **Control CPU:** 
* Adjust CPU the minimum and maximum frequencies,
* Select governor,
* Toggle boost,
* Change TDP: on Intel through the kernel's RAPL power limit; on AMD through ryzen_smu, only on CPU families with confirmed commands: the PPT limit on Ryzen 3000, 5000, 7000 and 9000 desktop, and the STAPM, fast and slow limits on mobile Ryzen (Raven Ridge through Strix Halo, the Steam Deck, and the 7000/9000 HX chips). The SMU's answer is shown, and where the PM table is known, the limit is read back,
* Set the AMD Curve Optimizer offset for all cores (PBO on desktop Ryzen), only on CPUs with a confirmed SMU command: Ryzen 5000, 7000 and 9000 desktop (and the 7000/9000 HX laptop chips built from them), Ryzen 4000 and 5000 mobile, and the Steam Deck. On Renoir, Lucienne, Cezanne, Rembrandt, Phoenix and Hawk Point the integrated GPU's curve offset can be set as well (not on the Steam Deck, where the SMU doesn't accept it). Needs the ryzen_smu driver loaded. The SMU's answer is shown, and where the SMU can report it the offset is read back
* Set the CPU temperature limit (Tctl) on all of the AMD families above with power limits, and switch the power mode (power saving / max performance) on mobile Ryzen
* "Read Current Values" reads the AMD power limits and curve offsets from the SMU (one password prompt) so the sliders show the real values
* Set Intel Energy Performance Bias

- **GPU Monitoring:** 
* Load, current clock, temperature and memory use per GPU,
* Every GPU in the system is listed (integrated and dedicated), software renderers such as llvmpipe never are,
* Supported: AMD (amdgpu), Intel (i915 and xe), NVIDIA (proprietary driver, through NVML), Qualcomm Adreno, Arm Mali (panfrost, panthor and kbase) and other GPUs with a DRM or devfreq driver,
* Load comes from the driver where it reports it, otherwise from the kernel's standard per-program GPU usage (DRM fdinfo), so new drivers work without changes

- **Control GPU:** 
* Limit the maximum GPU clock (AMD, Intel, NVIDIA, devfreq GPUs such as Adreno and Mali). On AMD GPUs, including integrated ones, any clock in the kernel's allowed range can be chosen when the kernel offers OverDrive (on many GPUs this needs the `amdgpu.ppfeaturemask` boot option); otherwise the GPU's own clock levels are used,
* Set core and memory clock offsets on NVIDIA GPUs. These go through NVML, so they work on both Wayland and X11 without Coolbits; on drivers where NVML can't set offsets, nvidia-settings is used instead (X11 with Coolbits bit 8 set, e.g. `Coolbits "8"` or `"28"`). The offset ranges are the ones the driver reports for your card, and the option only appears if the card allows offsets
* GPU clock limits and NVML clock offsets can be applied on boot (see "Apply on Boot" below); nvidia-settings offsets last until the X session ends

## Getting Started

Simply clone the repository with,

```sh
git clone https://github.com/Neol00/LinuxVitals.git
```

then run,

```sh
cd LinuxVitals
```

```sh
chmod +x ./install.sh
```

```sh
./install.sh
```

or run the application directly with.

```sh
python launch.py
```

You could also download one of the release package files, though cloning the repository is generally recommended.

On initial launch, the application generates a `config.ini` file within the `.config` folder of your home directory. This file contains tunable settings that can be adjusted either directly within the `config.ini` file or through the application interface.

The application dynamically searches for system-specific CPU files to access and modify. It saves the directories and files to a JSON cache file located in the `.cache` folder of your home directory. If this cache file exists, the application will bypass the search and utilize the cache to reduce unnecessary CPU usage. The cache also records the kernel version, CPU frequency driver, firmware (BIOS) version, board, CPU model and CPU count; when any of these changes, for example after a kernel or BIOS update, the search runs again automatically. Should you still encounter issues, manually deleting the cache file will force the application to perform a new search.

The cache file (`~/.cache/LinuxVitals/directory_cache.json`) is meant to be readable and editable by hand. It is split into sections:

* `cpu`: the CPU directory, the Intel turbo switch, the temperature sensor, the files of every CPU thread under `threads` (governor, speed limits, boost and so on) and the CPU's cache sizes
* `intel_power_limit`: the Intel RAPL power limit files
* `proc`: the `/proc` files used for CPU load, CPU details and memory
* `gpu`: the exact GPU names (looked up once through Vulkan); edit a name to change what is shown
* `system`: the kernel and hardware the search was made for

Change a path to point the application elsewhere, or set it to `null` (or remove it) to leave that feature out. Hand edits are kept until the `system` section no longer matches, at which point the file is searched and written again. The temperature sensor is checked again at every start, because thermal zone numbers can change between boots.

If you want the settings to be applied automatically on subsequent system startups, enable the "Apply on Boot" option in the settings window. This option is only available after you have applied a setting, as it will only activate the settings you have specifically modified. This option creates a systemd service at `/etc/systemd/system/linuxvitals.service` and a complementary script at `/usr/local/bin/apply_linuxvitals_settings.sh`, which includes the commands necessary to apply the set settings. If you wish to disable and remove the service and script, simply deactivate the "Apply on Boot" option or do so manually.

While "Apply on Boot" is enabled, every setting you apply is added to the boot script in the same password prompt. At startup the application checks your saved settings against the system: settings that no longer fit (for example a frequency limit outside a new allowed range, a governor that is no longer offered, or a GPU that was removed) are removed and listed, and if the boot script no longer matches your settings you are offered to update it. The boot script itself only applies the settings on the hardware and firmware they were saved for; after a BIOS, board, CPU or GPU change it skips them until you have opened the application. After a kernel update the settings are still applied.

## Prerequisites

What things you need to run the application and how to install them:

* python
* gtk4
* polkit
* gobject-introspection
* python-gobject
* ryzen_smu (for AMD Ryzen CPU's full functionality)
* NVIDIA proprietary driver (for NVIDIA GPU monitoring and clock control; NVML comes with it)
* nvidia-settings (optional, only used for NVIDIA clock offsets when NVML can't set them)

Arch Linux:

```sh
sudo pacman -Sy --needed python gtk4 polkit gobject-introspection python-gobject
```

If you are using a AMD Ryzen CPU i recommend that you download and install ryzen_smu manually from:
```sh
https://github.com/amkillam/ryzen_smu
```

## Credits

* [GTK](https://www.gtk.org/) for the graphical interface.
* [ryzen_smu](https://github.com/amkillam/ryzen_smu) for talking to the SMU on AMD Ryzen CPUs.
* Thanks to [RyzenAdj](https://github.com/FlyGoat/RyzenAdj) and [ZenStates-Core](https://github.com/irusanov/ZenStates-Core): the AMD power limit and Curve Optimizer commands in LinuxVitals are based on their work.

## License

This application is licensed under the GPLv3 License - see the LICENSE file for details.

## Support

For support or other inquiries, email: noelejemyr@protonmail.com
