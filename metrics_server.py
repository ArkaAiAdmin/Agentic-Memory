# backward compat - real implementation is in infra/metrics_server
import sys
import infra.metrics_server as _real

def __getattr__(name):
    return getattr(_real, name)

def __dir__():
    return sorted(set(object.__dir__(_real)) | set(dir(_real)))

if __name__ == "__main__":
    raise SystemExit(_real.main())

if __name__ in sys.modules:
    from infra._shim import install_shim
    install_shim(__name__, _real)
