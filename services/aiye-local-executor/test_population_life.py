import sys, tempfile, subprocess, unittest, threading
from concurrent.futures import ThreadPoolExecutor
from population_life import Colony, MODELS

class Life(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=t.name
        self.c=Colony(t.name)
        self.c.birth("a",MODELS,11000,["audit"])

    def test_process_death(self):
        script="""import os,sys
from population_life import Colony
Colony(sys.argv[1]).ask('a','job1','task',lambda *a:os._exit(27))
"""
        self.assertEqual(subprocess.run([sys.executable,"-c",script,self.root]).returncode,27)
        c=Colony(self.root)
        with self.assertRaisesRegex(ValueError,"uncertain"):
            c.ask("a","job1","task",self.fail)
        with self.assertRaises(ValueError): c.change("a","retire")
        with self.assertRaises(ValueError): c.settle("job1",MODELS[1],{},20)
        c.settle("job1",MODELS[0],{},20)
        c.settle("job1",MODELS[0],{},20)
        self.assertEqual(c.ask("a","job1","task",self.fail),({},20))
        self.assertEqual(c.state("a")["spent"],20)
        with self.assertRaises(ValueError): c.settle("job1",MODELS[0],{},21)
        with self.assertRaises(ValueError): c.ask("a","job1","changed",self.fail)

    def test_race(self):
        ready=threading.Event()
        done=threading.Event()
        def slow(*args):
            ready.set()
            done.wait(5)
            return {},11
        with ThreadPoolExecutor(2) as pool:
            job=pool.submit(self.c.ask,"a","j","x",slow)
            self.assertTrue(ready.wait(3))
            try:
                with self.assertRaises(ValueError): Colony(self.root).ask("a","j","x",self.fail)
            finally: done.set()
            job.result()
        self.assertEqual(self.c.state("a")["spent"],11)

    def test_identity(self):
        c=self.c
        c.change("a","sleep")
        with self.assertRaises(ValueError): c.ask("a","j","x",self.fail)
        c=Colony(self.root)
        c.change("a","wake")
        c.change("a","switch",MODELS[1])
        self.assertEqual(c.state("a")["model"],MODELS[1])
        with self.assertRaises(ValueError): c.birth("b",MODELS,1,["write"],["a"])
        c.birth("b",[MODELS[0]],1,["audit"],["a"])
        with self.assertRaises(ValueError): c.ask("b","j","x",self.fail)
        c.change("a","retire")
        with self.assertRaises(ValueError): c.change("a","wake")
        with self.assertRaises(ValueError): c.birth("a",MODELS,1,[])
        self.assertEqual(c.state("b")["parents"],["a"])
