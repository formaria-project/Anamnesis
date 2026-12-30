"""Один лидер фоновых воркеров; блокировка переходит после освобождения."""
import anamnesis


def test_worker_leader_lock_is_exclusive_and_released(mod):
    # Пока TestClient не поднят, глобального лидера в этом процессе нет.
    assert mod._WORKER_LEADER_HANDLE is None
    first = mod._try_acquire_worker_lock()
    assert first is not None
    try:
        # Другое соединение (как в соседнем процессе) лидером стать не может.
        assert mod._try_acquire_worker_lock() is None
    finally:
        mod._release_worker_lock_handle(first)
    # После освобождения роль снова доступна.
    again = mod._try_acquire_worker_lock()
    assert again is not None
    mod._release_worker_lock_handle(again)
