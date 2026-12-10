"""OpenUI Blender Renderer.

A native Blender renderer for OpenUI Lang 1.0. Install as a Blender add-on, open
the 3D Viewport sidebar, and choose the OpenUI tab.
"""

bl_info = {
    "name": "OpenUI Generative UI Renderer",
    "author": "Himanshu Kumar",
    "version": (0, 1, 2),
    "blender": (4, 2, 0),
    "location": "3D Viewport > Sidebar > OpenUI",
    "description": "Render streaming OpenUI Lang as native Blender interface controls",
    "category": "Interface",
}

try:
    import bpy
except ImportError:  # allow the parser/runtime to be tested outside Blender
    bpy = None

if bpy is not None:
    from . import operators, panel

    CLASSES = operators.CLASSES + panel.CLASSES
else:
    CLASSES = ()


def register() -> None:
    if bpy is None:
        raise RuntimeError("openui_blender.register() requires Blender's bpy module")
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    operators.start_refresh_timer()


def unregister() -> None:
    if bpy is None:
        return
    operators.stop_refresh_timer()
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
