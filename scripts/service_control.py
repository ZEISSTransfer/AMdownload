"""Guest-side shutdown limited to this wrapper process group."""
GUEST_SERVICE_BLOCK = r'''
        LITE_ARGS_FILE=/.lite-qemu-args /bin/busybox setsid /system/bin/lite </dev/null &
        lite_pid=$!
        (
            while IFS= read -r command; do
                if [ "$command" = "q" ]; then
                    echo "[local-service] shutdown-requested"
                    /bin/busybox kill -TERM -- "-$lite_pid" 2>/dev/null || /bin/busybox kill -TERM "$lite_pid" 2>/dev/null || true
                    count=0
                    while /bin/busybox kill -0 "$lite_pid" 2>/dev/null && [ "$count" -lt 15 ]; do
                        /bin/busybox sleep 1
                        count=$((count + 1))
                    done
                    if /bin/busybox kill -0 "$lite_pid" 2>/dev/null; then
                        echo "[local-service] native-termination-escalated"
                        /bin/busybox kill -KILL -- "-$lite_pid" 2>/dev/null || /bin/busybox kill -KILL "$lite_pid" 2>/dev/null || true
                    fi
                    break
                fi
            done
        ) </dev/console &
        input_pid=$!
        wait "$lite_pid"
        rc=$?
        /bin/busybox kill -TERM "$input_pid" 2>/dev/null || true
        wait "$input_pid" 2>/dev/null || true
        echo "[local-service] payload-exit=$rc"
'''
