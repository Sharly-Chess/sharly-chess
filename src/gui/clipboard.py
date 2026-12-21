"""Copying text to the clipboard of the system, from the GUI thread."""

import sys


def copy_to_clipboard(text: str) -> None:
    if sys.platform == 'darwin':
        from rubicon.objc import ObjCClass

        pasteboard = ObjCClass('NSPasteboard').generalPasteboard
        pasteboard.clearContents()
        pasteboard.setString(text, forType='public.utf8-plain-text')
    elif sys.platform == 'win32':
        from System.Windows.Forms import Clipboard

        Clipboard.SetText(text)
    else:
        from gi.repository import Gdk, Gtk

        if Gtk.get_major_version() >= 4:
            Gdk.Display.get_default().get_clipboard().set(text)
        else:
            Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)
