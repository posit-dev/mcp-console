"""Return an explicit startup error while keeping the kernel alive."""

from typing import Any
from ipykernel.ipkernel import IPythonKernel
from ipykernel.kernelapp import IPKernelApp


class FailedInfoKernel(IPythonKernel):
    async def kernel_info_request(self, stream: Any, ident: Any, parent: dict) -> None:
        self.session.send(
            stream,
            "kernel_info_reply",
            {
                "status": "aborted",
                "ename": "StartupError",
                "evalue": "failed handshake",
                "traceback": [],
            },
            parent,
            ident=ident,
        )


IPKernelApp.launch_instance(kernel_class=FailedInfoKernel)
