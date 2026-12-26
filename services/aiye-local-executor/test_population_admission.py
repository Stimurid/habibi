import unittest
from population_admission import admit

class Scope(unittest.TestCase):
    def test_gim34(self):
        a=("34","control","final","large","execute")
        b=("34","experience","final","small","undo")
        facts={"table":(a,"IndexError"),"diagnosis":(b,"old-index")}
        self.assertEqual(admit(facts,[(a,["diagnosis"],"old-index")],{a},True,True)[0],"REWORK")
        self.assertEqual(admit(facts,[(a,["table"],"bad-input")],{a})[0],"REWORK")

    def test_gim33(self):
        a=("33","D","1","all","generation")
        b=("33","D","2","large","recolor")
        facts={"cut":(a,"truncated"),"edges":(b,"conflicts")}
        claims=[(a,["cut"],"truncated")]
        self.assertEqual(admit(facts,claims,{a,b},True,True)[0],"REWORK")
        claims.append((b,["edges"],"conflicts"))
        self.assertEqual(admit(facts,claims,{a,b})[0],"INDEPENDENT_REVIEW")
        self.assertEqual(admit(facts,claims,{a,b},True)[0],"OWNER_REVIEW")
