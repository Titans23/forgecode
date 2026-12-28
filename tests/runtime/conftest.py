"""Linux CI owns the /proc supervisor suite. Windows exercises the Job Object owner."""
import sys

collect_ignore = ['test_cleanup_receipt.py'] if not sys.platform.startswith('linux') else []
