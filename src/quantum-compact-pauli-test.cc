// GPL-2.0-or-later; see COPYING.
#include "Calculator.h"
#include "QuantumCompactPauli.h"
#include "QuantumNotation.h"
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>
namespace {
unsigned checks=0;
EvaluationOptions eo;
void equal(const std::string &a,const std::string &b) {
 MathStructure result=CALCULATOR->calculate("("+a+")==("+b+")",eo);
 if(!result.isNumber() || !result.number().isOne())throw std::runtime_error(a+" != "+b);
 ++checks;
}
void rejects(const std::string &a) {
 while(CALCULATOR->message())CALCULATOR->nextMessage();
 CALCULATOR->calculate(a,eo);bool error=false;
 while(CALCULATOR->message()) {error|=CALCULATOR->message()->type()==MESSAGE_ERROR;CALCULATOR->nextMessage();}
 if(!error)throw std::runtime_error("Expected rejection: "+a);
 ++checks;
}
std::string compact(unsigned n,unsigned x,unsigned z,unsigned p=0) {
 return "qcompactpauli("+std::to_string(n)+","+std::to_string(x)+","+std::to_string(z)+","+std::to_string(p)+")";
}
std::string vector(const std::vector<std::string> &items) {
 std::string out="vector(";
 for(const auto &item:items) {if(out!="vector(")out+=",";out+=item;}
 return out+")";
}
unsigned edge(unsigned x,unsigned y,bool vertical=false) {return 1u<<(17-(9*vertical+3*(y%3)+x%3));}
}
int main() {try {
 Calculator calculator;if(!calculator.loadGlobalDefinitions())throw std::runtime_error("Definitions unavailable");
#ifdef LOCAL_CHECKPOINT
 registerQuantumCompactPauli(calculator);
#endif
 eo.approximation=APPROXIMATION_EXACT;
 equal(translateQuantum("compact_pauli(-iYIIIIIIIIIIIIIIIII)"),"[18,131072,131072,2]");
 equal(translateQuantum("compact_multiply(compact_pauli(X),compact_pauli(Y))"),"[1,0,1,1]");
 // Independent one-qubit matrix table: I, X, Y, Z. Row/column dot products
 // establish every product including all four scalar phases.
 const unsigned xs[]={0,1,1,0},zs[]={0,0,1,1},phases[]={0,0,3,0};
 const unsigned target[4][4]={{0,1,2,3},{1,0,3,2},{2,3,0,1},{3,2,1,0}};
 const unsigned extra[4][4]={{0,0,0,0},{0,0,1,3},{0,3,0,1},{0,1,3,0}};
 for(unsigned a=0;a<4;++a)for(unsigned b=0;b<4;++b)for(unsigned p=0;p<4;++p)for(unsigned q=0;q<4;++q) {
  unsigned c=target[a][b];
  equal("qcompactmultiply("+compact(1,xs[a],zs[a],(phases[a]+p)%4)+","+compact(1,xs[b],zs[b],(phases[b]+q)%4)+")",compact(1,xs[c],zs[c],(phases[c]+extra[a][b]+p+q)%4));
 }
 std::vector<std::string> stars,faces,all;
 for(unsigned y=0;y<3;++y)for(unsigned x=0;x<3;++x) {
  stars.push_back(compact(18,edge(x,y)|edge(x+2,y)|edge(x,y,true)|edge(x,y+2,true),0));
  faces.push_back(compact(18,0,edge(x,y)|edge(x,y+1)|edge(x,y,true)|edge(x+1,y,true)));
 }
 all=stars;all.insert(all.end(),faces.begin(),faces.end());std::string group=vector(all);
 for(const auto &a:all)for(const auto &b:all)equal("qcompactcommutes("+a+","+b+")","1");
 for(const auto &family:{stars,faces}) {
  std::string product=compact(18,0,0);
  for(const auto &p:family)product="qcompactmultiply("+product+","+p+")";
  equal(product,compact(18,0,0));
 }
 equal("qcompactrank("+group+")","16");
 equal("qcompactdimension("+group+")","4");
 equal("qcompactdistance("+group+",3)","3");
 rejects("qcompactdistance("+group+",2)");
 // Independent geometric syndrome oracle: Z meets its two endpoint vertices;
 // X meets the two incident faces. Y has both endpoint pairs.
 for(unsigned vertical=0;vertical<2;++vertical)for(unsigned y=0;y<3;++y)for(unsigned x=0;x<3;++x)for(unsigned letter=1;letter<=3;++letter) {
  unsigned bit=edge(x,y,vertical);std::vector<std::string> expected(18,"0");
  if(letter&2) {
   expected[3*y+x]="1";
   expected[3*((y+vertical)%3)+(x+!vertical)%3]="1";
  }
  if(letter&1) {
   expected[9+3*y+x]="1";
   expected[9+3*((y+(!vertical ? 2:0))%3)+(x+(vertical ? 2:0))%3]="1";
  }
  const std::string error=compact(18,(letter&1)?bit:0,(letter&2)?bit:0,letter==3?3:0);
  equal("qcompactsyndrome("+group+","+error+")",vector(expected));
  equal("qcompactcorrection("+group+","+vector(expected)+",1)",error);
 }
 // Three independent Z checks uniquely locate X faults. Weight order,
 // ties (X before Y), zero syndrome, and a redundant final check are observable.
 const std::string checks3="vector([3,0,1,0],[3,0,2,0],[3,0,4,0])";
 equal("qcompactcorrection("+checks3+",[0,0,0],0)",compact(3,0,0));
 equal("qcompactcorrection("+checks3+",[1,0,1],3)",compact(3,5,0));
 equal("qcompactcorrection("+checks3+",[1,1,1],3)",compact(3,7,0));
 rejects("qcompactcorrection("+checks3+",[1,1,1],2)");
 rejects("qcompactcorrection("+checks3+",[0,2,0],1)");
 rejects("qcompactcorrection("+checks3+",[0,0],1)");
 rejects("qcompactcorrection("+checks3+",[0,0,0],4)");
 rejects("qcompactcorrection(vector([1,0,1,0],[1,0,1,0]),[0,1],1)");
 equal(translateQuantum("compact_correction(vector(compact_pauli(ZZI),compact_pauli(IZZ)),[1,1],1)"),compact(3,2,0));
 equal("qcompactcorrection(vector([4,3,0,0],[4,0,3,0],[4,12,0,0],[4,0,12,0]),[1,1,1,1],2)",compact(4,5,5,2));
 std::vector<std::string> many(64,compact(1,0,0)), last(64,"0");
 const std::string repetition="vector([3,0,6,0],[3,0,3,0])";
 for(unsigned word=0;word<4;++word) {
  const unsigned masks[]={0,1,4,2};
  equal("qcompactcorrection("+repetition+",qbitlabel("+std::to_string(word)+",2),1)",compact(3,masks[word],0));
 }
 rejects("qcompactcorrection("+repetition+",qbitlabel(1,3),1)");
 many.back()=compact(1,0,1);last.back()="1";
 equal("qcompactcorrection("+vector(many)+",qbitlabel(1,64),1)",compact(1,1,0));
 std::vector<std::string> first=many;
 std::swap(first.front(),first.back());
 equal("qcompactcorrection("+vector(first)+",qbitlabel(2^63,64),1)",compact(1,1,0));
 equal("qcompactcorrection("+vector(many)+","+vector(last)+",1)",compact(1,1,0));
 // Nine colored faces generate both types of check in IBM-064's 19-qubit code.
 std::vector<std::string> color;
 for(unsigned face:{2484u,45568u,475136u,4968u,84096u,23u,186624u,9792u,46u}) {
  color.push_back(compact(19,face,0));
  color.push_back(compact(19,0,face));
 }
 rejects("qcompactdistance("+vector(color)+",4)");
 equal("qcompactdistance("+vector(color)+",5)","5");
 equal("qcompactdistance("+vector(color)+",25)","5");
 rejects("qcompactdistance("+vector(color)+",26)");
 // Mixed five-qubit generators. The last independent syndrome bit is bit 63.
 std::vector<std::string> perfect(64,compact(5,0,0));
 perfect[0]=compact(5,18,12);
 perfect[1]=compact(5,9,6);
 perfect[2]=compact(5,20,3);
 perfect[63]=compact(5,10,17);
 equal("qcompactdistance("+vector(perfect)+",5)","3");
 rejects("qcompactdistance("+vector(perfect)+",2)");
 equal("qcompactdistance(vector([1,0,0,0]),4)","1");
 unsigned zh=0,zv=0,xh=0,xv=0;
 for(unsigned q=0;q<3;++q) {zh|=edge(q,0);zv|=edge(0,q,true);xh|=edge(0,q);xv|=edge(q,0,true);}
 std::vector<std::string> loops={compact(18,0,zh),compact(18,0,zv),compact(18,xh,0),compact(18,xv,0)};
 for(const auto &loop:loops)for(const auto &g:all)equal("qcompactcommutes("+loop+","+g+")","1");
 for(unsigned a=0;a<4;++a)for(unsigned b=0;b<4;++b)
  equal("qcompactcommutes("+loops[a]+","+loops[b]+")",((a+2)%4==b)?"0":"1");
 for(const auto &bad:{"qcompactpauli(0,0,0,0)","qcompactpauli(26,0,0,0)","qcompactpauli(18,262144,0,0)","qcompactpauli(18,0,0,4)","qcompactpauli(18,0,0,1/2)","qcompactrank(vector([1,1,0,0],[1,0,1,0]))","qcompactrank(vector([1,0,0,2]))","qcompactrank(vector([1,0,0,1]))","qcompactrank(vector([1,1,0,0],[1,1,0,2]))","qcompactmultiply([1,0,0,0],[2,0,0,0])","qcompactdistance(vector([1,0,0,0]),0)","qcompactdistance(vector([1,0,1,0]),3)","qcompactlogicals(vector([1,0,1,0]))","qcompactisstabilizer(vector([1,0,1,0]),[2,0,0,0])"})rejects(bad);
 // Compact stabilizer membership and symplectic logical-pair generation (DEV-11).
 auto checkLogicals=[&](const std::string &gexpr,unsigned qubits,unsigned logicals,const std::string &genCheck) {
  std::string lexpr="qcompactlogicals("+gexpr+")";
  MathStructure out=calculator.calculate(lexpr,eo);
  if(!out.isMatrix() || out.rows()!=2*logicals || out.columns()!=4)throw std::runtime_error("Unexpected logical pair shape");
  ++checks;
  for(unsigned i=0;i<logicals;++i) {
   std::string xi="row("+lexpr+","+std::to_string(2*i+1)+")", zi="row("+lexpr+","+std::to_string(2*i+2)+")";
   equal("qcompactmultiply("+xi+","+xi+")",compact(qubits,0,0,0));
   equal("qcompactmultiply("+zi+","+zi+")",compact(qubits,0,0,0));
   equal("qcompactisstabilizer("+gexpr+","+xi+")","0");
   equal("qcompactisstabilizer("+gexpr+","+zi+")","0");
   equal("qcompactcommutes("+xi+","+genCheck+")","1");
   equal("qcompactcommutes("+zi+","+genCheck+")","1");
   for(unsigned j=0;j<logicals;++j) {
    std::string xj="row("+lexpr+","+std::to_string(2*j+1)+")", zj="row("+lexpr+","+std::to_string(2*j+2)+")";
    equal("qcompactcommutes("+xi+","+xj+")","1");
    equal("qcompactcommutes("+zi+","+zj+")","1");
    equal("qcompactcommutes("+xi+","+zj+")",i==j ? "0" : "1");
   }
  }
 };
 // 3-qubit repetition code [[3,1,1]], 5-qubit code [[5,1,3]], 7-qubit Steane [[7,1,3]], 18-qubit toric [[18,2,3]], 19-qubit color [[19,1,5]].
 checkLogicals(repetition,3,1,compact(3,0,6));
 equal("qcompactisstabilizer("+repetition+","+compact(3,0,5)+")","1");
 equal("qcompactisstabilizer("+repetition+","+compact(3,0,5,2)+")","0");
 equal("qcompactisstabilizer("+repetition+","+compact(3,1,0)+")","0");
 equal(translateQuantum("compact_is_stabilizer(vector(compact_pauli(ZZI),compact_pauli(IZZ)),compact_multiply(compact_pauli(ZII),compact_pauli(ZZI)))"),"0");
 equal("qcompactisstabilizer("+repetition+",qcompactmultiply("+compact(3,4,0)+",qcompactcorrection("+repetition+",qcompactsyndrome("+repetition+","+compact(3,4,0)+"),1)))","1");
 equal("qcompactisstabilizer("+repetition+",qcompactmultiply("+compact(3,3,0)+",qcompactcorrection("+repetition+",qcompactsyndrome("+repetition+","+compact(3,3,0)+"),1)))","0");
 checkLogicals("vector("+perfect[0]+","+perfect[1]+","+perfect[2]+","+perfect[63]+")",5,1,perfect[0]);
 std::vector<std::string> steane={compact(7,120,0),compact(7,102,0),compact(7,85,0),compact(7,0,120),compact(7,0,102),compact(7,0,85)};
 checkLogicals(vector(steane),7,1,steane[0]);
 checkLogicals(group,18,2,all[0]);
 for(const auto &l:loops)equal("qcompactisstabilizer("+group+","+l+")","0");
 equal("qcompactisstabilizer("+group+","+all[0]+")","1");
 equal("qcompactisstabilizer("+group+",qcompactmultiply("+all[0]+","+all[1]+"))","1");
 checkLogicals(vector(color),19,1,color[0]);
 MathStructure natLog=calculator.calculate(translateQuantum("compact_logicals(vector(compact_pauli(ZZI),compact_pauli(IZZ)))"),eo);
 if(!natLog.isMatrix() || natLog.rows()!=2 || natLog.columns()!=4)throw std::runtime_error("compact_logicals alias failed");
 ++checks;
 equal(compact(25,33554431,33554431,3),"[25,33554431,33554431,3]");
 std::cout<<"PASS: "<<checks<<" compact Pauli checks\n";return 0;
}catch(const std::exception &e) {std::cerr<<e.what()<<'\n';return 1;}}
