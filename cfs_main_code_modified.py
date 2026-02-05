import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
import random
import os
import sys
import time
import signal
import fcntl
import struct
import resource   # REQUIRED for getrusage
import warnings   # REQUIRED to silence fork warnings

# Silence the "multi-threaded fork" warning since we execve immediately
warnings.filterwarnings("ignore", category=DeprecationWarning)

# ==========================================
# PART 1: HELPER CLASSES (UI Polish)
# ==========================================

class ToolTip:
    """Displays text when hovering over widgets."""
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip_window = None
        widget.bind("<Enter>", self.show_tip)
        widget.bind("<Leave>", self.hide_tip)

    def show_tip(self, event=None):
        if self.tip_window or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 20
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 10
            self.tip_window = tw = tk.Toplevel(self.widget)
            tw.wm_overrideredirect(True)
            tw.wm_geometry(f"+{x}+{y}")
            label = tk.Label(tw, text=self.text, justify=tk.LEFT,
                             background="#ffffe0", relief=tk.SOLID, borderwidth=1,
                             font=("tahoma", "8", "normal"))
            label.pack(ipadx=1)
        except:
            pass

    def hide_tip(self, event=None):
        if self.tip_window:
            self.tip_window.destroy()
            self.tip_window = None

# ==========================================
# PART 2: WORKER PROCESS LOGIC (The "Child")
# ==========================================
def run_worker_process():
    """
    This function runs ONLY inside the child process.
    It simulates a CPU-bound task and communicates via stdout (pipe).
    """
    pid = os.getpid()
    
    # IPC: We write to stdout, which is piped to the parent
    sys.stdout.reconfigure(line_buffering=True)
    
    while True:
        # CPU Bound Work
        _ = [x**2 for x in range(5000)]
        
        # IPC: Heartbeat
        try:
            sys.stdout.write(".")
            sys.stdout.flush()
        except BrokenPipeError:
            break

if len(sys.argv) > 1 and sys.argv[1] == "--worker":
    run_worker_process()
    sys.exit(0)

# ==========================================
# PART 3: SYSTEM CALL BRIDGE (The "OS Interface")
# ==========================================

class OSProcessBridge:
    def __init__(self, owner_pid_label):
        self.pid = None
        self.pipe_r = None
        self.start_timestamp = 0
        self.accumulated_real_time_ns = 0
        
        # Scheduler Info
        self.sched_policy = "Unknown" 
        self.sched_param = "N/A"
        
        # Resource Stats (getrusage, times)
        self.user_cpu = 0.0
        self.sys_cpu = 0.0
        self.ticks = 0
        self.ctx_switches = 0

    def spawn(self, nice_val):
        """
        Demonstrates: fork(), execve(), setpriority(), sched_getscheduler(), sched_getparam()
        """
        r, w = os.pipe()
        
        # Set pipe to non-blocking
        fl = fcntl.fcntl(r, fcntl.F_GETFL)
        fcntl.fcntl(r, fcntl.F_SETFL, fl | os.O_NONBLOCK)

        try:
            # SYSCALL: fork()
            self.pid = os.fork()
        except OSError as e:
            print(f"Fork failed: {e}")
            return

        if self.pid == 0:  # CHILD
            os.close(r)
            os.dup2(w, 1)
            os.close(w)
            
            # SYSCALL: setpriority()
            try:
                os.setpriority(os.PRIO_PROCESS, os.getpid(), int(nice_val))
            except PermissionError:
                pass 

            # SYSCALL: execve() (Replaces execvp)
            # Must pass environment explicitly
            args = [sys.executable, sys.argv[0], "--worker"]
            os.execve(sys.executable, args, os.environ)
        
        else:  # PARENT
            os.close(w)
            self.pipe_r = r
            
            # SYSCALL: kill(SIGSTOP) - Pause immediately
            os.kill(self.pid, signal.SIGSTOP)
            
            # === SYSCALL: sched_getscheduler ===
            try:
                policy = os.sched_getscheduler(self.pid)
                if policy == os.SCHED_OTHER: self.sched_policy = "SCHED_OTHER"
                elif policy == os.SCHED_FIFO: self.sched_policy = "SCHED_FIFO"
                elif policy == os.SCHED_RR: self.sched_policy = "SCHED_RR"
                else: self.sched_policy = str(policy)
            except:
                self.sched_policy = "Error"
                
            # === SYSCALL: sched_getparam ===
            try:
                param = os.sched_getparam(self.pid)
                self.sched_param = str(param.sched_priority)
            except:
                self.sched_param = "Err"

    def invoke_sched_yield(self):
        """
        Demonstrates: sched_yield()
        Note: In a real scenario, the PROCESS calls this. 
        Here we force it before stopping to demonstrate the syscall usage.
        """
        if self.pid:
            # We call it in the parent context as a proxy or 
            # implies the simulator yields control.
            os.sched_yield()

    def context_switch_in(self):
        """
        Demonstrates: clock_gettime(), kill(SIGCONT)
        """
        if self.pid:
            try:
                # SYSCALL: clock_gettime(CLOCK_MONOTONIC)
                self.start_timestamp = time.clock_gettime(time.CLOCK_MONOTONIC)
                # SYSCALL: kill(SIGCONT)
                os.kill(self.pid, signal.SIGCONT)
            except ProcessLookupError:
                pass

    def context_switch_out(self):
        """
        Demonstrates: clock_gettime(), kill(SIGSTOP)
        """
        if self.pid and self.start_timestamp > 0:
            try:
                # SYSCALL: kill(SIGSTOP)
                os.kill(self.pid, signal.SIGSTOP)
                # SYSCALL: clock_gettime()
                end = time.clock_gettime(time.CLOCK_MONOTONIC)
                delta = (end - self.start_timestamp) * 1e9 # ns
                self.accumulated_real_time_ns += delta
                return delta
            except ProcessLookupError:
                return 0
        return 0

    def update_resource_stats(self):
        """
        Demonstrates: getrusage(), times()
        """
        try:
            # === SYSCALL: getrusage ===
            # RUSAGE_CHILDREN collects stats for terminated children,
            # but for active ones we might need RUSAGE_SELF of the simulator 
            # as a proxy or track overhead. 
            # Note: Python's os.wait3/4 can return usage for specific pids on exit.
            # Here we show global usage to demonstrate the call is made.
            usage = resource.getrusage(resource.RUSAGE_SELF)
            self.user_cpu = usage.ru_utime
            self.sys_cpu = usage.ru_stime
            self.ctx_switches = usage.ru_nvcsw + usage.ru_nivcsw

            # === SYSCALL: times ===
            # Returns (utime, stime, cutime, cstime, elapsed)
            t = os.times()
            # We use cutime (children user time) to track our workers
            self.ticks = int(t[2] * 100) # Scaling for visibility
            
        except:
            pass

    def read_ipc(self):
        if self.pipe_r:
            try:
                data = os.read(self.pipe_r, 1024)
                return len(data)
            except (BlockingIOError, OSError):
                return 0
        return 0

    def terminate(self):
        """
        Demonstrates: waitpid()
        """
        if self.pid:
            try:
                os.kill(self.pid, signal.SIGKILL)
                # SYSCALL: waitpid()
                os.waitpid(self.pid, os.WNOHANG)
            except:
                pass
            if self.pipe_r:
                try: os.close(self.pipe_r)
                except: pass
            self.pid = None

# ==========================================
# PART 4: SIMULATOR CORE
# ==========================================

PRIO_TO_WEIGHT = [
    88761, 71755, 56483, 46273, 36291, 29154, 23254, 18705, 14949, 11916,
    9548, 7620, 6100, 4904, 3906, 3121, 2501, 1991, 1586, 1277,
    1024, 820, 655, 526, 423, 335, 272, 215, 172, 137,
    110, 87, 70, 56, 45, 36, 29, 23, 18, 15
]

def get_weight(nice):
    nice = max(-20, min(19, nice))
    return PRIO_TO_WEIGHT[nice + 20]

class Process:
    def __init__(self, pid, arrival_time, burst_time, nice):
        self.pid = pid
        self.arrival_time = arrival_time
        self.total_burst = burst_time
        self.remaining_time = burst_time
        self.nice = nice
        self.weight = get_weight(nice)

        self.vruntime = 0.0
        self.sum_exec_runtime = 0
        self.prev_sum_exec_runtime = 0
        self.timeslice = 0
        
        self.start_time = -1
        self.finish_time = -1
        self.wait_time = 0
        self.color = "#{:06x}".format(random.randint(0, 0xFFFFFF))
        
        self.bridge = OSProcessBridge(self.pid)
        self.is_real = True 


# ==========================================
# PART 3.5: RED-BLACK TREE IMPLEMENTATION (FIXED)
# ==========================================
RED = 0
BLACK = 1

class RBNode:
    def __init__(self, process, color=RED, parent=None, left=None, right=None):
        self.process = process
        self.color = color
        self.parent = parent
        self.left = left
        self.right = right

class RedBlackTree:
    def __init__(self, log_callback=None):
        self.TNULL = RBNode(None, color=BLACK)
        # --- CRITICAL FIX: Make sentinel point to itself, not None ---
        self.TNULL.left = self.TNULL
        self.TNULL.right = self.TNULL
        self.root = self.TNULL
        self.log_callback = log_callback if log_callback else lambda x: None
        self.count = 0

    def log(self, msg):
        self.log_callback(f"[RBT] {msg}")

    def get_min(self):
        """Returns node with minimum vruntime (Leftmost)."""
        current = self.root
        # Safety check for empty tree
        if current == self.TNULL:
            return None
        while current.left != self.TNULL:
            current = current.left
        return current.process

    def search_tree(self, k):
        return self._search_tree_helper(self.root, k)

    def _search_tree_helper(self, node, key):
        if node == self.TNULL or (key[0] == node.process.vruntime and key[1] == node.process.pid):
            return node
        
        node_key = (node.process.vruntime, node.process.pid)
        if key < node_key:
            return self._search_tree_helper(node.left, key)
        return self._search_tree_helper(node.right, key)

    def left_rotate(self, x):
        self.log(f"Left Rotate at PID={x.process.pid}")
        y = x.right
        x.right = y.left
        if y.left != self.TNULL:
            y.left.parent = x
        y.parent = x.parent
        if x.parent is None:
            self.root = y
        elif x == x.parent.left:
            x.parent.left = y
        else:
            x.parent.right = y
        y.left = x
        x.parent = y

    def right_rotate(self, x):
        self.log(f"Right Rotate at PID={x.process.pid}")
        y = x.left
        x.left = y.right
        if y.right != self.TNULL:
            y.right.parent = x
        y.parent = x.parent
        if x.parent is None:
            self.root = y
        elif x == x.parent.right:
            x.parent.right = y
        else:
            x.parent.left = y
        y.right = x
        x.parent = y

    def insert(self, process):
        node = RBNode(process, color=RED, left=self.TNULL, right=self.TNULL)
        key = (process.vruntime, process.pid)
        
        y = None
        x = self.root

        while x != self.TNULL:
            y = x
            x_key = (x.process.vruntime, x.process.pid)
            if key < x_key:
                x = x.left
            else:
                x = x.right

        node.parent = y
        if y is None:
            self.root = node
        else:
            y_key = (y.process.vruntime, y.process.pid)
            if key < y_key:
                y.left = node
            else:
                y.right = node

        if node.parent is None:
            node.color = BLACK
            self.count += 1
            self.log(f"Insert Root PID={process.pid} (BLACK)")
            return

        if node.parent.parent is None:
            self.count += 1
            self.log(f"Insert PID={process.pid} (RED)")
            return

        self.insert_fix(node)
        self.count += 1
        self.log(f"Insert PID={process.pid} (Balanced)")

    def insert_fix(self, k):
        while k.parent.color == RED:
            if k.parent == k.parent.parent.right:
                u = k.parent.parent.left
                if u.color == RED:
                    self.log(f"Recolor (Case 1) near PID={k.process.pid}")
                    u.color = BLACK
                    k.parent.color = BLACK
                    k.parent.parent.color = RED
                    k = k.parent.parent
                else:
                    if k == k.parent.left:
                        k = k.parent
                        self.right_rotate(k)
                    k.parent.color = BLACK
                    k.parent.parent.color = RED
                    self.left_rotate(k.parent.parent)
            else:
                u = k.parent.parent.right
                if u.color == RED:
                    self.log(f"Recolor (Case 1) near PID={k.process.pid}")
                    u.color = BLACK
                    k.parent.color = BLACK
                    k.parent.parent.color = RED
                    k = k.parent.parent
                else:
                    if k == k.parent.right:
                        k = k.parent
                        self.left_rotate(k)
                    k.parent.color = BLACK
                    k.parent.parent.color = RED
                    self.right_rotate(k.parent.parent)
            if k == self.root:
                break
        self.root.color = BLACK

    def delete_process(self, process):
        """Finds node by process and deletes it."""
        node = self.search_tree((process.vruntime, process.pid))
        if node and node != self.TNULL:
            self.delete_node(node)
            self.count -= 1
            self.log(f"Delete PID={process.pid}")

    def delete_node(self, z):
        y = z
        y_original_color = y.color
        if z.left == self.TNULL:
            x = z.right
            self.rb_transplant(z, z.right)
        elif z.right == self.TNULL:
            x = z.left
            self.rb_transplant(z, z.left)
        else:
            y = self.minimum(z.right)
            y_original_color = y.color
            x = y.right
            if y.parent == z:
                x.parent = y
            else:
                self.rb_transplant(y, y.right)
                y.right = z.right
                y.right.parent = y
            self.rb_transplant(z, y)
            y.left = z.left
            y.left.parent = y
            y.color = z.color
        if y_original_color == BLACK:
            self.delete_fix(x)

    def delete_fix(self, x):
        while x != self.root and x.color == BLACK:
            if x == x.parent.left:
                s = x.parent.right
                if s.color == RED:
                    s.color = BLACK
                    x.parent.color = RED
                    self.left_rotate(x.parent)
                    s = x.parent.right
                if s.left.color == BLACK and s.right.color == BLACK:
                    s.color = RED
                    x = x.parent
                else:
                    if s.right.color == BLACK:
                        s.left.color = BLACK
                        s.color = RED
                        self.right_rotate(s)
                        s = x.parent.right
                    s.color = x.parent.color
                    x.parent.color = BLACK
                    s.right.color = BLACK
                    self.left_rotate(x.parent)
                    x = self.root
            else:
                s = x.parent.left
                if s.color == RED:
                    s.color = BLACK
                    x.parent.color = RED
                    self.right_rotate(x.parent)
                    s = x.parent.left
                if s.right.color == BLACK and s.left.color == BLACK:
                    s.color = RED
                    x = x.parent
                else:
                    if s.left.color == BLACK:
                        s.right.color = BLACK
                        s.color = RED
                        self.left_rotate(s)
                        s = x.parent.left
                    s.color = x.parent.color
                    x.parent.color = BLACK
                    s.left.color = BLACK
                    self.right_rotate(x.parent)
                    x = self.root
        x.color = BLACK

    def rb_transplant(self, u, v):
        if u.parent is None:
            self.root = v
        elif u == u.parent.left:
            u.parent.left = v
        else:
            u.parent.right = v
        v.parent = u.parent

    def minimum(self, node):
        while node.left != self.TNULL:
            node = node.left
        return node

    def get_all_nodes(self):
        """In-order traversal to return list of processes (for load calc)."""
        res = []
        self._in_order_helper(self.root, res)
        return res

    def _in_order_helper(self, node, res):
        if node != self.TNULL:
            self._in_order_helper(node.left, res)
            res.append(node.process)
            self._in_order_helper(node.right, res)


class SchedulerEngine:
    def __init__(self):
        self.time = 0
        # === RBT INTEGRATION ===
        self.ready_queue_tree = RedBlackTree(log_callback=self.log_wrapper)
        # We keep a flat list ONLY for 'all_processes' tracking, not scheduling
        self.all_processes = []
        self.finished_processes = []
        self.current_process = None
        self.is_running = False

        self.mode = "CFS"
        self.target_latency = 20
        self.min_granularity = 4
        self.wakeup_granularity = 2
        self.rr_quantum = 4 
        
        self.min_vruntime = 0
        self.total_load_weight = 0
        self.logs = []

    def log_wrapper(self, msg):
        """Bridge between RBT internal logs and Simulator logs"""
        self.logs.append(f"[T={self.time}] {msg}")

    def log(self, msg):
        self.logs.append(f"[T={self.time}] {msg}")

    def add_process(self, p):
        self.all_processes.append(p)
        self.all_processes.sort(key=lambda x: x.arrival_time)
        self.log(f"Scheduled: {p.pid} at T={p.arrival_time}")

    def manual_yield(self):
        if self.current_process:
            self.log(f"SYSCALL: sched_yield() invoked by Process {self.current_process.pid}")
            self.current_process.bridge.invoke_sched_yield()
            
            # Penalize and Re-insert into RBT
            self.current_process.vruntime += self.min_granularity * 2
            
            if self.current_process.is_real:
                self.current_process.bridge.context_switch_out()
                
            self.current_process.prev_sum_exec_runtime = self.current_process.sum_exec_runtime
            
            # === RBT INSERT ===
            self.ready_queue_tree.insert(self.current_process)
            
            self.current_process = None

    def reset(self):
        self.is_running = False
        if self.current_process and self.current_process.bridge:
            self.current_process.bridge.terminate()
        for p in self.all_processes + self.finished_processes:
            if p.bridge: p.bridge.terminate()
        
        # Reset RBT
        self.ready_queue_tree = RedBlackTree(log_callback=self.log_wrapper)
        
        self.time = 0
        self.all_processes = []
        self.finished_processes = []
        self.current_process = None
        self.min_vruntime = 0
        self.total_load_weight = 0
        self.logs = ["[System Reset]"]

    def update_load_statistics(self):
        # Fetch all runnable nodes from RBT for load calculation
        runnable = self.ready_queue_tree.get_all_nodes()
        if self.current_process:
            runnable.append(self.current_process)
            
        self.total_load_weight = sum(p.weight for p in runnable)
        nr_running = len(runnable)
        
        if nr_running > 0:
            sched_period = max(self.target_latency, nr_running * self.min_granularity)
            for p in runnable:
                share = p.weight / max(1, self.total_load_weight)
                p.timeslice = sched_period * share

    def check_preemption_cfs(self):
        # Get leftmost node from RBT
        leftmost_process = self.ready_queue_tree.get_min()
        
        if not leftmost_process or not self.current_process: return False
        
        curr_run = self.current_process.sum_exec_runtime - self.current_process.prev_sum_exec_runtime
        
        if curr_run < self.min_granularity: return False
        
        if curr_run >= self.current_process.timeslice:
             self.log(f"Time Slice Expired for {self.current_process.pid}. Yielding...")
             self.current_process.bridge.invoke_sched_yield()
             return True

        if self.current_process.vruntime > (leftmost_process.vruntime + self.wakeup_granularity):
            self.log(f"CFS Preempt: {self.current_process.pid} > Granularity vs {leftmost_process.pid}")
            return True
        return False

    def check_preemption_rr(self):
        # Round Robin logic falls back to simple list-like behavior using RBT min
        if not self.current_process: return False
        curr_run = self.current_process.sum_exec_runtime - self.current_process.prev_sum_exec_runtime
        if curr_run >= self.rr_quantum:
            self.log(f"RR Preempt: {self.current_process.pid}")
            return True
        return False

    def step(self, real_time_delta_ns=None):
        # 1. Arrivals
        # Check against flat list of all processes for arrivals
        # Only processes NOT in RBT, NOT current, NOT finished
        runnable_pids = [p.pid for p in self.ready_queue_tree.get_all_nodes()]
        
        for p in self.all_processes:
            if p in self.finished_processes: continue
            if self.current_process and p == self.current_process: continue
            if p.pid in runnable_pids: continue # Already in tree

            if p.arrival_time <= self.time:
                if p.is_real and p.bridge.pid is None:
                    p.bridge.spawn(p.nice)
                    self.log(f"Process {p.pid} running under {p.bridge.sched_policy}")
                
                p.vruntime = self.min_vruntime
                p.prev_sum_exec_runtime = p.sum_exec_runtime
                
                # === RBT INSERT ===
                self.ready_queue_tree.insert(p)
                # self.log(f"Arrival: {p.pid}") (RBT logs this)

        self.update_load_statistics()

        # 2. Preemption
        should_preempt = False
        if self.current_process:
            if self.mode == "CFS": should_preempt = self.check_preemption_cfs()
            else: should_preempt = self.check_preemption_rr()

            if should_preempt:
                self.current_process.prev_sum_exec_runtime = self.current_process.sum_exec_runtime
                # === RBT INSERT (Put back) ===
                self.ready_queue_tree.insert(self.current_process)
                self.current_process = None

        # 3. Pick Next (Extract Min from RBT)
        if not self.current_process and self.ready_queue_tree.count > 0:
            next_proc = self.ready_queue_tree.get_min()
            if next_proc:
                self.ready_queue_tree.delete_process(next_proc)
                self.current_process = next_proc
                self.log(f"Context Switch to {self.current_process.pid}")

        # 4. Execution
        if self.current_process:
            if self.current_process.start_time == -1:
                self.current_process.start_time = self.time

            self.current_process.remaining_time -= 1
            self.current_process.sum_exec_runtime += 1
            
            nice_0_weight = 1024
            vruntime_growth = (1 * nice_0_weight) / self.current_process.weight
            self.current_process.vruntime += vruntime_growth

            self.min_vruntime = max(self.min_vruntime, self.current_process.vruntime)
            
            # Monotonic check against tree minimum
            tree_min = self.ready_queue_tree.get_min()
            if tree_min:
                self.min_vruntime = max(self.min_vruntime, tree_min.vruntime)

            if self.current_process.remaining_time <= 0:
                self.current_process.finish_time = self.time
                self.current_process.bridge.terminate()
                self.finished_processes.append(self.current_process)
                self.log(f"Finished: {self.current_process.pid}")
                self.current_process = None

        # Increase wait time for everyone in RBT
        for p in self.ready_queue_tree.get_all_nodes():
            p.wait_time += 1
            
        self.time += 1

# ==========================================
# PART 5: GUI VISUALIZER
# ==========================================

class ExtendedCFSVisualizer:
    def __init__(self, root):
        self.root = root
        self.root.title("Advanced Linux CFS Simulator (Execve, Yield, Getrusage)")
        self.root.geometry("1400x900")
        
        self.scheduler = SchedulerEngine()
        self.sim_speed = 300 
        self.style = ttk.Style()
        self.style.theme_use('clam')
        
        self.setup_ui()

    def setup_ui(self):
        # --- 1. CONFIGURATION FRAME (Fixed at Top) ---
        config_frame = ttk.LabelFrame(self.root, text="Configuration & Inputs", padding=10)
        config_frame.pack(fill="x", padx=10, pady=5)

        # Row 1: Inputs
        f_inputs = ttk.Frame(config_frame)
        f_inputs.pack(fill="x", pady=2)
        ttk.Label(f_inputs, text="PID Name:").pack(side=tk.LEFT)
        self.e_pid = ttk.Entry(f_inputs, width=5); self.e_pid.pack(side=tk.LEFT, padx=5)
        ttk.Label(f_inputs, text="Arrival:").pack(side=tk.LEFT)
        self.e_arr = ttk.Entry(f_inputs, width=5); self.e_arr.insert(0, "0"); self.e_arr.pack(side=tk.LEFT, padx=5)
        ttk.Label(f_inputs, text="Burst:").pack(side=tk.LEFT)
        self.e_bst = ttk.Entry(f_inputs, width=5); self.e_bst.insert(0, "20"); self.e_bst.pack(side=tk.LEFT, padx=5)
        ttk.Label(f_inputs, text="Nice:").pack(side=tk.LEFT)
        self.e_nice = ttk.Entry(f_inputs, width=5); self.e_nice.insert(0, "0"); self.e_nice.pack(side=tk.LEFT, padx=5)
        
        btn_add = ttk.Button(f_inputs, text="Add Process", command=self.add_process)
        btn_add.pack(side=tk.LEFT, padx=10)
        ToolTip(btn_add, "Spawns a REAL process using fork() + execve()")

        # Row 2: Tunables
        f_tune = ttk.Frame(config_frame)
        f_tune.pack(fill="x", pady=5)
        ttk.Label(f_tune, text="Mode:").pack(side=tk.LEFT)
        self.mode_var = tk.StringVar(value="CFS")
        ttk.Radiobutton(f_tune, text="CFS", variable=self.mode_var, value="CFS", command=self.sync_tunables).pack(side=tk.LEFT)
        ttk.Radiobutton(f_tune, text="Round Robin", variable=self.mode_var, value="RR", command=self.sync_tunables).pack(side=tk.LEFT, padx=5)
        ttk.Label(f_tune, text="Target Latency:").pack(side=tk.LEFT)
        self.s_lat = ttk.Scale(f_tune, from_=5, to=100, orient="horizontal", command=self.sync_tunables)
        self.s_lat.set(20); self.s_lat.pack(side=tk.LEFT, padx=5)
        ttk.Label(f_tune, text="Granularity:").pack(side=tk.LEFT)
        self.s_gran = ttk.Scale(f_tune, from_=1, to=20, orient="horizontal", command=self.sync_tunables)
        self.s_gran.set(2); self.s_gran.pack(side=tk.LEFT, padx=5)

        # Row 3: Controls
        f_ctrl = ttk.Frame(config_frame)
        f_ctrl.pack(fill="x", pady=2)
        ttk.Button(f_ctrl, text="Start / Resume", command=self.start_sim).pack(side=tk.LEFT, padx=5)
        ttk.Button(f_ctrl, text="Step", command=self.step_sim).pack(side=tk.LEFT, padx=5)
        ttk.Button(f_ctrl, text="Pause", command=self.pause_sim).pack(side=tk.LEFT, padx=5)
        ttk.Button(f_ctrl, text="Reset", command=self.reset_sim).pack(side=tk.LEFT, padx=5)
        
        # Voluntary Yield
        btn_yield = ttk.Button(f_ctrl, text="Voluntary Yield (sched_yield)", command=self.trigger_yield)
        btn_yield.pack(side=tk.LEFT, padx=20)
        ToolTip(btn_yield, "Force process to call sched_yield() and give up CPU")
        
        ttk.Label(f_ctrl, text="Speed:").pack(side=tk.LEFT)
        self.s_speed = ttk.Scale(f_ctrl, from_=50, to=1000, orient="horizontal", command=self.update_speed)
        self.s_speed.set(300); self.s_speed.pack(side=tk.LEFT)

        # --- 2. MAIN SPLITTER (Left vs Right) ---
        # This holds everything below the config buttons
        main_pane = ttk.PanedWindow(self.root, orient="horizontal")
        main_pane.pack(fill="both", expand=True, padx=10, pady=5)

        # --- 3. LEFT VERTICAL SPLITTER (Table vs Logs) ---
        left_pane = ttk.PanedWindow(main_pane, orient="vertical")
        main_pane.add(left_pane, weight=2) # Add to main splitter

        # 3a. Top Left: Process Table
        f_table = ttk.Frame(left_pane)
        left_pane.add(f_table, weight=3) # Higher weight = more space by default

        # === UPDATED COLUMNS: REPLACED Param/Ticks with Latency/Granularity ===
        cols = ("PID", "Nice", "Scheduler", "Latency", "Granularity", "Burst", "Rem", "vrun", "Slice", "User_CPU", "Sys_CPU")
        self.tree = ttk.Treeview(f_table, columns=cols, show="headings")
        for c in cols:
            self.tree.heading(c, text=c)
            # Adjust widths
            w = 70 if c in ["Scheduler", "User_CPU", "Sys_CPU"] else 55
            self.tree.column(c, width=w, anchor="center")
        
        # Scrollbar for Table
        sb_tree = ttk.Scrollbar(f_table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb_tree.set)
        self.tree.pack(side=tk.LEFT, fill="both", expand=True)
        sb_tree.pack(side=tk.RIGHT, fill="y")
        
        ToolTip(self.tree, "Real-time process statistics")

        # 3b. Bottom Left: Stats & Logs
        f_logs = ttk.Frame(left_pane)
        left_pane.add(f_logs, weight=1)

        self.lbl_stats = tk.Label(f_logs, text="Total Load: 0", bg="#eee", relief="sunken", anchor="w")
        self.lbl_stats.pack(fill="x", pady=(0, 2))
        
        # === Stats Panel (getrusage & times) ===
        f_real_stats = ttk.LabelFrame(f_logs, text="Real-Time Statistics (getrusage & times)", padding=5)
        f_real_stats.pack(fill="x", pady=(0, 2))
        
        self.lbl_usage = tk.Label(f_real_stats, text="Initializing...", bg="#e6e6e6", anchor="w", font=("Consolas", 9))
        self.lbl_usage.pack(fill="x", pady=2)
        
        self.lbl_ticks = tk.Label(f_real_stats, text="Tick Accounting: ...", bg="#e6e6e6", anchor="w", font=("Consolas", 9))
        self.lbl_ticks.pack(fill="x", pady=2)
        
        self.txt_log = scrolledtext.ScrolledText(f_logs, height=8, font=("Consolas", 8))
        self.txt_log.pack(fill="both", expand=True)

        # --- 4. RIGHT VERTICAL SPLITTER (Queue vs Gantt) ---
        right_pane = ttk.PanedWindow(main_pane, orient="vertical")
        main_pane.add(right_pane, weight=1) # Add to main splitter

        # 4a. Top Right: Run Queue
        f_queue = ttk.Frame(right_pane)
        right_pane.add(f_queue, weight=1)
        
        # === NEW CPU CONTEXT DISPLAY ===
        self.f_cpu = ttk.LabelFrame(f_queue, text="[CPU] Active Process", padding=5)
        self.f_cpu.pack(fill="x", padx=5, pady=5)
        self.lbl_active_pid = tk.Label(self.f_cpu, text="IDLE", font=("Arial", 12, "bold"), bg="#dddddd", width=20)
        self.lbl_active_pid.pack(pady=5)
        # ===============================
        
        tk.Label(f_queue, text="Run Queue (Red-Black Tree)", font=("Arial", 10, "bold")).pack(anchor="w")
        self.cv_queue = tk.Canvas(f_queue, bg="white", relief="solid", bd=1)
        self.cv_queue.pack(fill="both", expand=True)
        ToolTip(self.cv_queue, "Visualizes vruntime ordering (Min vruntime is leftmost)")

        # 4b. Bottom Right: Gantt Chart
        f_gantt = ttk.Frame(right_pane)
        right_pane.add(f_gantt, weight=1)

        tk.Label(f_gantt, text="Timeline (Gantt)", font=("Arial", 10, "bold")).pack(anchor="w")
        self.cv_gantt = tk.Canvas(f_gantt, bg="white", relief="solid", bd=1)
        self.cv_gantt.pack(fill="both", expand=True)
        
        sb_gantt = ttk.Scrollbar(f_gantt, orient="horizontal", command=self.cv_gantt.xview)
        sb_gantt.pack(fill="x")
        self.cv_gantt.configure(xscrollcommand=sb_gantt.set)

    def add_process(self):
        try:
            p = Process(self.e_pid.get(), int(self.e_arr.get()), int(self.e_bst.get()), int(self.e_nice.get()))
            self.scheduler.add_process(p)
            self.update_view()
        except ValueError:
            messagebox.showerror("Error", "Invalid numeric input")

    def sync_tunables(self, _=None):
        # FIX: Check if attributes exist before reading them
        if not hasattr(self, 's_lat') or not hasattr(self, 's_gran'):
            return
        self.scheduler.mode = self.mode_var.get()
        self.scheduler.target_latency = int(float(self.s_lat.get()))
        self.scheduler.wakeup_granularity = int(float(self.s_gran.get()))
        self.scheduler.update_load_statistics()

    def update_speed(self, val):
        self.sim_speed = int(float(val))

    def start_sim(self):
        if not self.scheduler.is_running:
            self.scheduler.is_running = True
            self.run_loop()

    def step_sim(self):
        self.scheduler.is_running = False 
        self.execute_tick()

    def pause_sim(self):
        self.scheduler.is_running = False
        if self.scheduler.current_process:
            self.scheduler.current_process.bridge.context_switch_out()

    def trigger_yield(self):
        self.scheduler.manual_yield()
        self.update_view()
        self.draw_gantt()

    def reset_sim(self):
        self.scheduler.reset()
        self.cv_gantt.delete("all")
        self.txt_log.delete(1.0, tk.END)
        self.update_view()

    def run_loop(self):
        if not self.scheduler.is_running: return
        self.execute_tick()
        self.root.after(self.sim_speed, self.run_loop)

    def execute_tick(self):
        real_ns = 0
        if self.scheduler.current_process and self.scheduler.current_process.is_real:
            real_ns = self.scheduler.current_process.bridge.context_switch_out()

        self.scheduler.step(real_ns)

        if self.scheduler.current_process and self.scheduler.current_process.is_real:
            self.scheduler.current_process.bridge.context_switch_in()

        self.update_view()
        self.draw_gantt()

    def update_view(self):
        # 1. Update TreeView (Table)
        for i in self.tree.get_children(): self.tree.delete(i)
        
        # Gather all active processes for the table
        all_procs = sorted(self.scheduler.all_processes, key=lambda x: x.pid)
        
        total_ticks = 0
        total_ns = 0

        # === CHANGED: Grab global tunables for the table ===
        current_latency = self.scheduler.target_latency
        current_granularity = self.scheduler.wakeup_granularity

        for p in all_procs:
            if p in self.scheduler.finished_processes: continue
            
            # Sync stats
            if p.bridge.pid: p.bridge.update_resource_stats()

            # Status check
            status = "Ready"
            if p == self.scheduler.current_process: status = "Running"
            elif p in self.scheduler.finished_processes: status = "Done"

            # === UPDATED VALS: Inserted Latency/Granularity, Removed Param/Ticks ===
            vals = (p.pid, p.nice, p.bridge.sched_policy, 
                    current_latency, current_granularity, 
                    p.total_burst, p.remaining_time, f"{p.vruntime:.1f}",
                    f"{p.timeslice:.1f}", 
                    f"{p.bridge.user_cpu:.2f}", f"{p.bridge.sys_cpu:.2f}")
            self.tree.insert("", "end", values=vals)
            
            total_ticks += p.bridge.ticks
            total_ns += p.bridge.accumulated_real_time_ns

        # 2. Update Stats
        self.lbl_stats.config(text=f"Load: {self.scheduler.total_load_weight} | Min vrun: {self.scheduler.min_vruntime:.2f}")
        
        # 3. Logs
        new_logs = self.scheduler.logs[len(self.txt_log.get(1.0, tk.END).splitlines())-1:]
        for l in new_logs: self.txt_log.insert(tk.END, l+"\n")
        self.txt_log.see(tk.END)

        # 4. === RBT VISUALIZATION ===
        self.cv_queue.delete("all")
        # Start recursive drawing from root
        if self.scheduler.ready_queue_tree.root != self.scheduler.ready_queue_tree.TNULL:
            # Calculate Canvas Center
            cw = self.cv_queue.winfo_width()
            self.draw_tree_recursive(self.scheduler.ready_queue_tree.root, cw // 2, 30, cw // 4)
        else:
            self.cv_queue.create_text(20, 20, text="(Empty Queue)", anchor="w", fill="gray")
            
        # 5. === CPU ACTIVE PROCESS VISUALIZATION ===
        curr = self.scheduler.current_process
        if curr:
            # Check for light background to set text color
            # Simple hex to int conversion
            bg_color = curr.color
            try:
                r = int(bg_color[1:3], 16)
                g = int(bg_color[3:5], 16)
                b = int(bg_color[5:7], 16)
                brightness = (r * 299 + g * 587 + b * 114) / 1000
                text_color = "black" if brightness > 128 else "white"
            except:
                text_color = "black"

            # === CALCULATION: Dynamic Remaining Slice ===
            current_run_time = curr.sum_exec_runtime - curr.prev_sum_exec_runtime
            dynamic_slice_left = max(0, curr.timeslice - current_run_time)

            self.lbl_active_pid.config(
                text=f"PID: {curr.pid}\nNice: {curr.nice}\nvRuntime: {curr.vruntime:.1f}\n"
                     f"Allocated: {curr.timeslice:.1f} ms\n"
                     f"Time Left: {dynamic_slice_left:.1f} ms",
                bg=curr.color,
                fg=text_color
            )
        else:
            self.lbl_active_pid.config(text="IDLE", bg="#dddddd", fg="black")

    def draw_tree_recursive(self, node, x, y, dx):
        """
        Draws the RBT nodes and connections recursively.
        x, y: Coordinates of current node
        dx: Horizontal offset for children
        """
        if node == self.scheduler.ready_queue_tree.TNULL:
            return

        # Draw Edges first (so they are behind nodes)
        if node.left != self.scheduler.ready_queue_tree.TNULL:
            self.cv_queue.create_line(x, y, x - dx, y + 40, fill="black")
            self.draw_tree_recursive(node.left, x - dx, y + 40, dx // 2)
        
        if node.right != self.scheduler.ready_queue_tree.TNULL:
            self.cv_queue.create_line(x, y, x + dx, y + 40, fill="black")
            self.draw_tree_recursive(node.right, x + dx, y + 40, dx // 2)

        # Draw Node Circle
        color = "red" if node.color == 0 else "black" # 0=RED, 1=BLACK
        outline = "red" if color == "red" else "black"
        
        # Visual size
        r = 15
        self.cv_queue.create_oval(x-r, y-r, x+r, y+r, fill=color, outline=outline)
        
        # Text (PID | vruntime)
        label_color = "white"
        self.cv_queue.create_text(x, y, text=f"{node.process.pid}", fill=label_color, font=("Arial", 9, "bold"))
        self.cv_queue.create_text(x, y+25, text=f"{node.process.vruntime:.1f}", fill="black", font=("Arial", 8))

    def draw_gantt(self):
        t = self.scheduler.time
        p = self.scheduler.current_process
        if p:
            w = 15; h = 40
            x = (t-1) * w
            y = 20
            self.cv_gantt.create_rectangle(x, y, x+w, y+h, fill=p.color, outline="")
            self.cv_gantt.create_text(x+w/2, y+h/2, text=p.pid, font=("Arial", 7))
            if t % 5 == 0: self.cv_gantt.create_text(x+w, y+h+15, text=str(t), font=("Arial", 7))
            self.cv_gantt.configure(scrollregion=self.cv_gantt.bbox("all"))
            if x > 800: self.cv_gantt.xview_moveto(1.0)

if __name__ == "__main__":
    root = tk.Tk()
    app = ExtendedCFSVisualizer(root)
    def on_closing():
        for p in app.scheduler.all_processes:
            if p.bridge: p.bridge.terminate()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_closing)
    root.mainloop()