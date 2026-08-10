import threading


class ThreadSafeSingletonMeta(type):
    """
    A thread-safe metaclass for creating Singletons.
    """

    # Dictionary to store the single instances of classes
    _instances = {}
    # Lock object to synchronize thread access during instance creation
    _lock = threading.Lock()

    def __call__(cls, *args, **kwargs):
        # First check (Double-checked locking pattern)
        # Avoids the overhead of acquiring the lock if the instance already exists
        if cls not in cls._instances:
            # Acquire the lock to ensure mutual exclusion
            with cls._lock:
                # Second check
                # Ensures another thread didn't create the instance while this thread was waiting for the lock
                if cls not in cls._instances:
                    cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]
