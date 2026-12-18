// GPL-2.0-or-later; see COPYING.
#include "Calculator.h"
#include "Function.h"
#include "QuantumEigensystem.h"
#include "QuantumNotation.h"
#include <cmath>
#include <complex>
#include <iostream>
#include <stdexcept>
#include <vector>

namespace {
using Complex=std::complex<double>;
unsigned checks=0;
void require(bool ok,const char *message) {if(!ok)throw std::runtime_error(message);++checks;}
Complex number(const MathStructure &value) {
 require(value.isNumber(),"Expected numeric entry");
 return {value.number().realPart().floatValue(),value.number().imaginaryPart().floatValue()};
}
void close(Complex actual,Complex expected,double tolerance=2e-10) {
 require(std::isfinite(std::abs(actual-expected)) && std::abs(actual-expected)<=tolerance,"Numerical mismatch");
}
struct Spectrum {MathStructure values,vectors;};
Spectrum check(Calculator &calculator,MathStructure matrix,const std::vector<double> &expected,const EvaluationOptions &eo) {
 const size_t n=matrix.rows();
 Spectrum spectrum;
 for(bool vectors:{false,true}) {
  MathStructure args;args.clearVector();args.addChild(matrix);
  MathStructure &out=vectors ? spectrum.vectors : spectrum.values;
  require(calculator.getFunction(vectors ? "qheigenvectors" : "qheigenvalues")->calculate(out,args,eo)==1,"Eigensolver failed");
  require(out.isMatrix() && out.rows()==n && out.columns()==(vectors ? n : 1),"Output dimensions");
  require(out.isApproximate(),"Numerical result must be approximate");
 }
 double scale=0;for(size_t r=1;r<=n;++r)for(size_t c=1;c<=n;++c)scale=std::max(scale,std::abs(number(*matrix.getElement(r,c))));
 if(scale==0)scale=1;
 for(size_t j=1;j<=n;++j) {
  Complex lambda=number(*spectrum.values.getElement(j,1));
  close(lambda/scale,expected[j-1]/scale);
  if(j>1)require(lambda.real()>=number(*spectrum.values.getElement(j-1,1)).real(),"Eigenvalues unsorted");
  for(size_t r=1;r<=n;++r) {
   Complex av=0;for(size_t c=1;c<=n;++c)av+=number(*matrix.getElement(r,c))/scale*number(*spectrum.vectors.getElement(c,j));
   close(av,lambda/scale*number(*spectrum.vectors.getElement(r,j)));
  }
  for(size_t k=1;k<=n;++k) {
   Complex dot=0;for(size_t r=1;r<=n;++r)dot+=std::conj(number(*spectrum.vectors.getElement(r,j)))*number(*spectrum.vectors.getElement(r,k));
   close(dot,j==k ? 1 : 0);
  }
 }
 return spectrum;
}
MathStructure complexMatrix(const std::vector<Complex> &data,size_t n) {
 MathStructure matrix;matrix.clearMatrix();matrix.resizeMatrix(n,n,m_zero);
 for(size_t r=0;r<n;++r)for(size_t c=0;c<n;++c) {
  Number re,im;re.setFloat(data[r*n+c].real());im.setFloat(data[r*n+c].imag());re.setImaginaryPart(im);
  *matrix.getElement(r+1,c+1)=re;
 }
 return matrix;
}
}
int main() {try {
 Calculator calculator;require(calculator.loadGlobalDefinitions(),"Definitions unavailable");
#ifdef LOCAL_CHECKPOINT
 registerQuantumEigensystem(calculator);
#endif
 calculator.setPrecision(40);EvaluationOptions eo;eo.approximation=APPROXIMATION_APPROXIMATE;
 auto literal=[&](const char *text){return calculator.calculate(text,eo);};
 // IBM-092 cell 4: correct code-output pairing, not swapped prose labels in cell 5.
 check(calculator,literal("[4,-1,0;-1,4,-1;0,-1,4]"),{4-std::sqrt(2.0),4,4+std::sqrt(2.0)},eo);
 check(calculator,literal("[0,-i;i,0]"),{-1,1},eo);
 check(calculator,literal("[1,1+i;1-i,2]"),{0,3},eo);
 check(calculator,complexMatrix({7},1),{7},eo);
 for(const char *name:{"qheigenvalues","qheigenvectors"}) {
  MathStructure singleton=complexMatrix({7},1);
  MathStructure evaluated(calculator.getFunction(name),&singleton,NULL);evaluated.eval(eo);
  require(evaluated.isMatrix() && evaluated.rows()==1 && evaluated.columns()==1,"Singleton evaluation collapsed");
 }
 check(calculator,literal("[0,0;0,0]"),{0,0},eo);
 check(calculator,literal("[3,0,0;0,3,0;0,0,3]"),{3,3,3},eo);
 check(calculator,literal("[1.000000005,0.000000005;0.000000005,1.000000005]"),{1,1.00000001},eo);
 check(calculator,literal("[4e200,-1e200,0;-1e200,4e200,-1e200;0,-1e200,4e200]"),{(4-std::sqrt(2.0))*1e200,4e200,(4+std::sqrt(2.0))*1e200},eo);
 check(calculator,literal("[4e-200,-1e-200,0;-1e-200,4e-200,-1e-200;0,-1e-200,4e-200]"),{(4-std::sqrt(2.0))*1e-200,4e-200,(4+std::sqrt(2.0))*1e-200},eo);
 // Fourier-conjugated spectra: independently known eigenvalues and degenerate
 // projectors. Never compare individual vectors in the repeated eigenspace.
 for(size_t n:{4,16,64}) {
  std::vector<Complex> basis(n*n),matrix(n*n,0);std::vector<double> diagonal(n);
  for(size_t j=0;j<n;++j)diagonal[j]=j<3 ? -2 : double(j);
  for(size_t r=0;r<n;++r)for(size_t c=0;c<n;++c)basis[r*n+c]=std::polar(1/std::sqrt(double(n)),2*std::acos(-1.0)*r*c/n);
  for(size_t r=0;r<n;++r)for(size_t c=0;c<n;++c)for(size_t j=0;j<n;++j)matrix[r*n+c]+=basis[r*n+j]*diagonal[j]*std::conj(basis[c*n+j]);
  Spectrum spectrum=check(calculator,complexMatrix(matrix,n),diagonal,eo);
  for(size_t r=0;r<n;++r)for(size_t c=0;c<n;++c) {
   Complex actual=0,expected=0;
   for(size_t j=0;j<3;++j) {
    actual+=number(*spectrum.vectors.getElement(r+1,j+1))*std::conj(number(*spectrum.vectors.getElement(c+1,j+1)));
    expected+=basis[r*n+j]*std::conj(basis[c*n+j]);
   }
   close(actual,expected);
  }
 }
 for(const char *expression:{"[1,2;0,1]","[i,0;0,1]","[1;2]","[1,0;0,x]","[inf,0;0,1]","[interval(1,2),0;0,1]","[1e400,0;0,1]","[1e-400,0;0,1]","[1e308,1e308;1e308,1e308]","[1e-200,0;0,1e200]"}) {
  MathStructure args;args.clearVector();args.addChild(literal(expression));
  for(const char *name:{"qheigenvalues","qheigenvectors"}) {
   while(calculator.message())calculator.nextMessage();MathStructure out;
   require(calculator.getFunction(name)->calculate(out,args,eo)==0,"Invalid input accepted");
   bool error=false;while(calculator.message()){if(calculator.message()->type()==MESSAGE_ERROR)error=true;calculator.nextMessage();}
   require(error,"Missing rejection diagnostic");
  }
 }
 MathStructure oversized;oversized.clearMatrix();oversized.resizeMatrix(65,65,m_zero);
 MathStructure args;args.clearVector();args.addChild(oversized);MathStructure out;
 require(calculator.getFunction("qheigenvalues")->calculate(out,args,eo)==0,"Dimension limit bypassed");
 // Generalized Hermitian eigensolver (DEV-12): full-rank IBM-092 cell-50 Krylov and regularized rank-deficient problems.
 auto genCheck=[&](const std::string &hExpr,const std::string &sExpr,const std::vector<double> &expected,double tol=-1,double checkTol=2e-8) {
  MathStructure hMat=literal(hExpr.c_str()),sMat=literal(sExpr.c_str());
  const size_t n=hMat.rows(),m=expected.size();
  MathStructure valArgs,vecArgs;
  valArgs.clearVector();valArgs.addChild(hMat);valArgs.addChild(sMat);
  vecArgs.clearVector();vecArgs.addChild(hMat);vecArgs.addChild(sMat);
  if(tol>0) {
   Number numTol;numTol.setFloat(tol);
   valArgs.addChild(MathStructure(numTol));
   vecArgs.addChild(MathStructure(numTol));
  }
  MathStructure gVals,gVecs;
  require(calculator.getFunction(tol>0 ? "qhgeigenvaluesreg" : "qhgeigenvalues")->calculate(gVals,valArgs,eo)==1,"Generalized eigenvalues failed");
  require(calculator.getFunction(tol>0 ? "qhgeigenvectorsreg" : "qhgeigenvectors")->calculate(gVecs,vecArgs,eo)==1,"Generalized eigenvectors failed");
  require(gVals.isMatrix() && gVals.rows()==m && gVals.columns()==1,"Generalized value dimensions");
  require(gVecs.isMatrix() && gVecs.rows()==n && gVecs.columns()==m,"Generalized vector dimensions");
  require(gVals.isApproximate() && gVecs.isApproximate(),"Generalized result must be approximate");
  for(size_t j=1;j<=m;++j) {
   Complex lambda=number(*gVals.getElement(j,1));
   close(lambda,expected[j-1],checkTol);
   for(size_t k=1;k<=m;++k) {
    Complex dot=0;
    for(size_t r=1;r<=n;++r) {
     Complex sc=0;for(size_t c=1;c<=n;++c)sc+=number(*sMat.getElement(r,c))*number(*gVecs.getElement(c,k));
     dot+=std::conj(number(*gVecs.getElement(r,j)))*sc;
    }
    close(dot,j==k ? 1 : 0,checkTol);
   }
  }
 };
 // Wait — check exact Krylov K=[v, Av, A^2 v] where A=[4,-1,0;-1,4,-1;0,-1,4], v=(1,0,0), K=[1,4,17;0,-1,-8;0,0,1].
 {
  MathStructure krylovNat=calculator.calculate(translateQuantum("hgeigenvalues(transpose([1,4,17;0,-1,-8;0,0,1])*[4,-1,0;-1,4,-1;0,-1,4]*[1,4,17;0,-1,-8;0,0,1],transpose([1,4,17;0,-1,-8;0,0,1])*[1,4,17;0,-1,-8;0,0,1])"),eo);
  require(krylovNat.isMatrix() && krylovNat.rows()==3 && krylovNat.columns()==1,"Krylov natural syntax failed");
  close(number(*krylovNat.getElement(1,1)),4-std::sqrt(2.0),1e-6);
  close(number(*krylovNat.getElement(2,1)),4.0,1e-6);
  close(number(*krylovNat.getElement(3,1)),4+std::sqrt(2.0),1e-6);
  MathStructure vecKrylov=calculator.calculate(translateQuantum("hgeigenvectors(transpose([1,4,17;0,-1,-8;0,0,1])*[4,-1,0;-1,4,-1;0,-1,4]*[1,4,17;0,-1,-8;0,0,1],transpose([1,4,17;0,-1,-8;0,0,1])*[1,4,17;0,-1,-8;0,0,1])"),eo);
  require(vecKrylov.isMatrix() && vecKrylov.rows()==3 && vecKrylov.columns()==3,"Krylov eigenvectors failed");
 }
 // Complex Hermitian (H, S): det(S)=3, det(H)=4, trace(S^-1 H)=4 -> 2 +- 2*sqrt(2/3).
 genCheck("[2,1+i;1-i,3]","[2,-i;i,2]",{2.0-2.0*std::sqrt(2.0/3.0),2.0+2.0*std::sqrt(2.0/3.0)},-1,1e-9);
 // Rank-deficient 3x3 overlap S = K^T K with K = [1,0,1;0,1,1;0,0,0] on H = K^T diag(2,5,9) K -> eigenvalues [2, 5].
 genCheck("[2,0,2;0,5,5;2,5,7]","[1,0,1;0,1,1;1,1,2]",{2.0,5.0},1e-8,1e-9);
 // Singleton 1x1 matrix preservation (both MathStructure API and quantum: translator).
 for(const char *name:{"qhgeigenvalues","qhgeigenvectors"}) {
  MathStructure h1=complexMatrix({6},1),s1=complexMatrix({2},1);
  MathStructure evaluated(calculator.getFunction(name),&h1,&s1,NULL);evaluated.eval(eo);
  require(evaluated.isMatrix() && evaluated.rows()==1 && evaluated.columns()==1,"Generalized singleton collapsed");
 }
 for(const char *expr:{"hgeigenvalues(matrix(1,1,[6]),matrix(1,1,[2]))","hgeigenvectors(matrix(1,1,[6]),matrix(1,1,[2]))"}) {
  MathStructure single=calculator.calculate(translateQuantum(expr),eo);
  require(single.isMatrix() && single.rows()==1 && single.columns()==1,"Translated generalized singleton collapsed");
 }
 // Rejections for singular S, indefinite S, mismatched sizes, invalid regularization threshold.
 for(const char *bad:{"qhgeigenvalues([1,0;0,1],[1,0;0,0])","qhgeigenvalues([1,0;0,1],[1,0;0,-1])","qhgeigenvaluesreg([1,0;0,1],[1,0;0,-1],1e-6)","qhgeigenvalues([1,0;0,1],[1])","qhgeigenvaluesreg([1,0;0,1],[1,0;0,1],0)","qhgeigenvaluesreg([1,0;0,1],[1,0;0,1],1)","qhgeigenvaluesreg([1,0;0,1],[1,0;0,1],inf)"}) {
  while(calculator.message())calculator.nextMessage();
  calculator.calculate(bad,eo);
  bool error=false;while(calculator.message()){if(calculator.message()->type()==MESSAGE_ERROR)error=true;calculator.nextMessage();}
  require(error,"Invalid generalized eigensystem accepted");
 }
 std::cout<<checks<<" Hermitian eigensystem checks passed\n";return 0;
 } catch(const std::exception &error){std::cerr<<error.what()<<'\n';return 1;}}
