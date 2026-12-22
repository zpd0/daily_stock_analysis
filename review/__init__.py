"""Multi-agent review layer wrapped around the upstream stock analysis.

Nothing here imports the upstream project at module import time: the hooks import it lazily, so the
package (and its tests) work without the cloned repository.
"""
