"""Sets up Django in the fork server that starts the DICOM task processes.

Only meant to be imported by the fork server and its children, see
`adit/core/utils/task_process.py`. Each child inherits everything loaded here, so nothing in
here may open a database connection or start a thread.
"""

import os

import django

# NumPy's OpenBLAS starts one thread per CPU when it gets imported
os.environ["OPENBLAS_NUM_THREADS"] = "1"

django.setup()
