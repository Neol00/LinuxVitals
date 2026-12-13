#!/usr/bin/env python3

# LinuxVitals - System Monitoring and Control Application for Linux
# Copyright (c) 2024 Noel Ejemyr <noelejemyr@protonmail.com>
#
# LinuxVitals is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# LinuxVitals is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Print the Vulkan name of every GPU, with the DRM nodes it belongs to.

The kernel only knows GPUs by chip id (e.g. "qcom,adreno-43050c01"); the
product name ("Adreno X1-85") lives in the user space driver (Mesa). Vulkan
reports both the name and, through VK_EXT_physical_device_drm, the
major:minor numbers of the device's DRM nodes, which identify the GPU in
/sys/class/drm exactly.

LinuxVitals runs this as a separate process: creating a Vulkan instance
loads every installed Vulkan driver, and a faulty one can't crash the app
that way. Output: a JSON list of
    {"name", "type", "render": [major, minor] or null, "primary": [...] or null}
CPU implementations (llvmpipe, lavapipe) are left out. Standard library only.
"""

import ctypes
import json
import sys

VK_SUCCESS = 0
VK_INCOMPLETE = 5
VK_STRUCTURE_TYPE_APPLICATION_INFO = 0
VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO = 1
VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2 = 1000059001
VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRM_PROPERTIES_EXT = 1000353000
VK_PHYSICAL_DEVICE_TYPE_CPU = 4
DEVICE_TYPES = {0: 'other', 1: 'integrated', 2: 'discrete', 3: 'virtual', 4: 'cpu'}


def vk_make_api_version(major, minor):
    return (major << 22) | (minor << 12)


VK_API_VERSION_1_1 = vk_make_api_version(1, 1)


class VkApplicationInfo(ctypes.Structure):
    _fields_ = [('sType', ctypes.c_int), ('pNext', ctypes.c_void_p),
                ('pApplicationName', ctypes.c_char_p), ('applicationVersion', ctypes.c_uint32),
                ('pEngineName', ctypes.c_char_p), ('engineVersion', ctypes.c_uint32),
                ('apiVersion', ctypes.c_uint32)]


class VkInstanceCreateInfo(ctypes.Structure):
    _fields_ = [('sType', ctypes.c_int), ('pNext', ctypes.c_void_p), ('flags', ctypes.c_uint32),
                ('pApplicationInfo', ctypes.POINTER(VkApplicationInfo)),
                ('enabledLayerCount', ctypes.c_uint32), ('ppEnabledLayerNames', ctypes.c_void_p),
                ('enabledExtensionCount', ctypes.c_uint32), ('ppEnabledExtensionNames', ctypes.c_void_p)]


class VkPhysicalDeviceProperties(ctypes.Structure):
    # Only the leading fields are used; VkPhysicalDeviceLimits and the rest
    # (under 1 KB) go into generous, 8-byte aligned padding
    _fields_ = [('apiVersion', ctypes.c_uint32), ('driverVersion', ctypes.c_uint32),
                ('vendorID', ctypes.c_uint32), ('deviceID', ctypes.c_uint32),
                ('deviceType', ctypes.c_int), ('deviceName', ctypes.c_char * 256),
                ('pipelineCacheUUID', ctypes.c_uint8 * 16),
                ('rest', ctypes.c_uint64 * 512)]


class VkPhysicalDeviceProperties2(ctypes.Structure):
    _fields_ = [('sType', ctypes.c_int), ('pNext', ctypes.c_void_p),
                ('properties', VkPhysicalDeviceProperties)]


class VkPhysicalDeviceDrmPropertiesEXT(ctypes.Structure):
    _fields_ = [('sType', ctypes.c_int), ('pNext', ctypes.c_void_p),
                ('hasPrimary', ctypes.c_uint32), ('hasRender', ctypes.c_uint32),
                ('primaryMajor', ctypes.c_int64), ('primaryMinor', ctypes.c_int64),
                ('renderMajor', ctypes.c_int64), ('renderMinor', ctypes.c_int64)]


class VkExtensionProperties(ctypes.Structure):
    _fields_ = [('extensionName', ctypes.c_char * 256), ('specVersion', ctypes.c_uint32)]


def _device_extensions(vk, device):
    count = ctypes.c_uint32(0)
    if vk.vkEnumerateDeviceExtensionProperties(device, None, ctypes.byref(count), None) != VK_SUCCESS:
        return set()
    props = (VkExtensionProperties * count.value)()
    if vk.vkEnumerateDeviceExtensionProperties(device, None, ctypes.byref(count), props) not in (
            VK_SUCCESS, VK_INCOMPLETE):
        return set()
    return {p.extensionName.decode(errors='replace') for p in props[:count.value]}


def list_gpus():
    vk = ctypes.CDLL('libvulkan.so.1')
    vk.vkGetPhysicalDeviceProperties.restype = None
    vk.vkGetPhysicalDeviceProperties2.restype = None

    # Properties2 is core in Vulkan 1.1; ask for it if the loader has it
    api = vk_make_api_version(1, 0)
    loader_version = ctypes.c_uint32(0)
    try:
        if vk.vkEnumerateInstanceVersion(ctypes.byref(loader_version)) == VK_SUCCESS \
                and loader_version.value >= VK_API_VERSION_1_1:
            api = VK_API_VERSION_1_1
    except AttributeError:
        pass

    app = VkApplicationInfo(sType=VK_STRUCTURE_TYPE_APPLICATION_INFO, pApplicationName=b"LinuxVitals",
                            pEngineName=b"LinuxVitals", apiVersion=api)
    info = VkInstanceCreateInfo(sType=VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO,
                                pApplicationInfo=ctypes.pointer(app))
    instance = ctypes.c_void_p()
    if vk.vkCreateInstance(ctypes.byref(info), None, ctypes.byref(instance)) != VK_SUCCESS:
        return []
    vk.vkDestroyInstance.restype = None
    try:
        count = ctypes.c_uint32(0)
        if vk.vkEnumeratePhysicalDevices(instance, ctypes.byref(count), None) != VK_SUCCESS:
            return []
        devices = (ctypes.c_void_p * count.value)()
        if vk.vkEnumeratePhysicalDevices(instance, ctypes.byref(count), devices) not in (
                VK_SUCCESS, VK_INCOMPLETE):
            return []

        gpus = []
        for device in devices[:count.value]:
            props = VkPhysicalDeviceProperties()
            vk.vkGetPhysicalDeviceProperties(ctypes.c_void_p(device), ctypes.byref(props))
            if props.deviceType == VK_PHYSICAL_DEVICE_TYPE_CPU:
                continue   # llvmpipe / lavapipe: software, not a GPU
            entry = {'name': props.deviceName.decode(errors='replace').strip(),
                     'type': DEVICE_TYPES.get(props.deviceType, 'other'),
                     'render': None, 'primary': None}
            if (api >= VK_API_VERSION_1_1 and props.apiVersion >= VK_API_VERSION_1_1
                    and 'VK_EXT_physical_device_drm' in _device_extensions(vk, ctypes.c_void_p(device))):
                drm = VkPhysicalDeviceDrmPropertiesEXT(sType=VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRM_PROPERTIES_EXT)
                props2 = VkPhysicalDeviceProperties2(sType=VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2,
                                                     pNext=ctypes.cast(ctypes.pointer(drm), ctypes.c_void_p))
                vk.vkGetPhysicalDeviceProperties2(ctypes.c_void_p(device), ctypes.byref(props2))
                if drm.hasRender:
                    entry['render'] = [drm.renderMajor, drm.renderMinor]
                if drm.hasPrimary:
                    entry['primary'] = [drm.primaryMajor, drm.primaryMinor]
            gpus.append(entry)
        return gpus
    finally:
        vk.vkDestroyInstance(instance, None)


if __name__ == '__main__':
    try:
        result = list_gpus()
    except (OSError, AttributeError) as e:   # no Vulkan loader, or a very old one
        print(f"Vulkan not available: {e}", file=sys.stderr)
        result = []
    print(json.dumps(result))
