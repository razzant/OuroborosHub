"""PowerPoint exchange for Slides: the converter seam of FORMAT.md §7.

``import_pptx(data)`` reads a PowerPoint file into the document model as a new copy;
``export_pptx(document, media_bytes)`` writes a deck back as an ordinary PowerPoint
file. PNG and JPEG pictures are sized for display using the EXIF orientation.
Only a picture needing rotation or mirroring is re-encoded for export.
The reader, the writer and the shared low-level pieces live beside this file.
"""
from .pptx_export import export_pptx
from .pptx_import import import_pptx

__all__ = ["import_pptx", "export_pptx"]
