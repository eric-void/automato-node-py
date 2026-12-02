# require python3
# -*- coding: utf-8 -*-

"""
Version of the node, MAJOR.MINOR.PATCH (independent from the core one).
The node publishes its versions in the "nodes" metadata (see modules/nodes.py), so clients and other nodes can show them.
"""

import platform

from automato.core import version as core_version
from automato.core import scripting_js

VERSION = '1.0.1'

def versions():
  """
  Versions of the running node: node, core, python and the scripting engine actually loaded
  """
  return {
    'node': VERSION,
    'core': core_version.VERSION,
    'python': platform.python_version(),
    'scripting_engine': scripting_js.engine,
  }

def versions_string(v = None):
  v = v or versions()
  return 'node {node}, core {core}, python {python}, scripting engine {scripting_engine}'.format(**v)
