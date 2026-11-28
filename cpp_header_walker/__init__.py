"""cpp_header_walker: interactive include-dependency graphs for C and C++.

Modules
-------
* :mod:`cpp_header_walker.command_parser` - extract include paths and defines from compiler commands.
* :mod:`cpp_header_walker.preprocessor` - directives, macros and ``#if`` evaluation.
* :mod:`cpp_header_walker.scanner` - include parsing/resolution, dependency & depender graphs.
* :mod:`cpp_header_walker.layout` - layered graph layout.
* :mod:`cpp_header_walker.graph_view` - interactive Tkinter graph canvas.
* :mod:`cpp_header_walker.widgets`, :mod:`cpp_header_walker.dialogs`, :mod:`cpp_header_walker.app` - the GUI.
"""

__version__ = "1.1.0"
