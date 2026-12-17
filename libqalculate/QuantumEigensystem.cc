// GPL-2.0-or-later; see COPYING.
#include "QuantumEigensystem.h"
#include "Calculator.h"
#include "Function.h"
#include <algorithm>
#include <cmath>
#include <complex>
#include <numeric>
#include <vector>

namespace {
using Complex = std::complex<double>;
struct Eigensystem {
 size_t size;
 std::vector<double> values;
 std::vector<Complex> vectors; // Row major; eigenvectors are columns.
};
struct GeneralizedEigensystem {
 size_t rows,columns;
 std::vector<double> values;
 std::vector<Complex> vectors; // Row major (rows x columns); eigenvectors are columns.
};
bool fail(const char *message) {
 CALCULATOR->error(true,message,NULL);return false;
}
bool finitePart(Number part,double &value) {
 if(part.isInterval() && !part.intervalToPrecision(12))return false;
 value=part.floatValue();
 return std::isfinite(value) && (value!=0 || part.isZero());
}
bool readHermitian(const MathStructure &input,const EvaluationOptions &eo,size_t &n,double &scale,std::vector<Complex> &scaled,std::vector<Complex> &hermitian) {
 if(!input.isMatrix() || input.rows()!=input.columns() || input.rows()==0 || input.rows()>64)
  return fail("Hermitian eigensystems require a square matrix of dimension 1 to 64.");
 n=input.rows();
 EvaluationOptions numeric=eo;numeric.approximation=APPROXIMATION_APPROXIMATE;
 scaled.assign(n*n,0);
 scale=0;
 for(size_t r=0;r<n;++r)for(size_t c=0;c<n;++c) {
  MathStructure entry=*input.getElement(r+1,c+1);entry.eval(numeric);
  double re,im;
  if(!entry.isNumber() || entry.number().isUndefined() || entry.number().isInfinite(false) ||
     !finitePart(entry.number().realPart(),re) || !finitePart(entry.number().imaginaryPart(),im))
   return fail("Hermitian eigensystems require finite numeric entries representable in double precision, without broad uncertainty.");
  scaled[r*n+c]=Complex(re,im);scale=std::max(scale,std::max(std::abs(re),std::abs(im)));
 }
 const double divisor=scale==0 ? 1.0 : scale;
 for(auto &z:scaled) {
  const Complex divided=z/divisor;
  if((z.real()!=0 && divided.real()==0) || (z.imag()!=0 && divided.imag()==0))
   return fail("Hermitian matrix scaling exceeds double precision range.");
  z=divided;
 }
 hermitian.assign(n*n,0);
 for(size_t r=0;r<n;++r)for(size_t c=0;c<n;++c) {
  if(std::abs(scaled[r*n+c]-std::conj(scaled[c*n+r]))>1e-12)
   return fail("Hermitian eigensystems require a Hermitian matrix (scaled tolerance 1e-12).");
  hermitian[r*n+c]=(scaled[r*n+c]+std::conj(scaled[c*n+r]))/2.0;
 }
 return true;
}
bool jacobiHermitian(size_t n,std::vector<Complex> a,std::vector<double> &sortedValues,std::vector<Complex> &sortedVectors) {
 std::vector<Complex> v(n*n,0);
 for(size_t r=0;r<n;++r)v[r*n+r]=1;
 // Complex cyclic Jacobi rotations. Unlike a real embedding, this retains
 // exactly n orthonormal complex vectors even for degenerate eigenvalues.
 bool converged=false;
 for(unsigned sweep=0;sweep<100;++sweep) {
  if(CALCULATOR->aborted())return false;
  double largest=0;
  for(size_t p=0;p<n;++p)for(size_t q=p+1;q<n;++q) {
   const double off=std::abs(a[p*n+q]);largest=std::max(largest,off);
   if(off<1e-15)continue;
   const Complex phase=a[p*n+q]/off;
   const double tau=(a[q*n+q].real()-a[p*n+p].real())/(2*off);
   const double t=std::copysign(1/(std::abs(tau)+std::hypot(1.0,tau)),tau);
   const double cosine=1/std::sqrt(1+t*t),sine=t*cosine;
   a[p*n+p]=a[p*n+p].real()-t*off;a[q*n+q]=a[q*n+q].real()+t*off;
   a[p*n+q]=a[q*n+p]=0;
   for(size_t k=0;k<n;++k) {
    Complex x=v[k*n+p],y=v[k*n+q];
    v[k*n+p]=cosine*x-sine*std::conj(phase)*y;
    v[k*n+q]=sine*phase*x+cosine*y;
    if(k==p || k==q)continue;
    x=a[k*n+p];y=a[k*n+q];
    a[k*n+p]=cosine*x-sine*std::conj(phase)*y;
    a[k*n+q]=sine*phase*x+cosine*y;
    a[p*n+k]=std::conj(a[k*n+p]);a[q*n+k]=std::conj(a[k*n+q]);
   }
  }
  if(largest<1e-14){converged=true;break;}
 }
 if(!converged)return fail("Hermitian eigensolver did not converge.");
 std::vector<size_t> order(n);std::iota(order.begin(),order.end(),0);
 std::stable_sort(order.begin(),order.end(),[&](size_t p,size_t q){return a[p*n+p].real()<a[q*n+q].real();});
 sortedValues.resize(n);sortedVectors.assign(n*n,0);
 for(size_t j=0;j<n;++j) {
  const size_t col=order[j];
  sortedValues[j]=a[col*n+col].real();
  for(size_t r=0;r<n;++r)sortedVectors[r*n+j]=v[r*n+col];
 }
 return true;
}
bool diagonalize(const MathStructure &input,const EvaluationOptions &eo,Eigensystem &result) {
 size_t n=0;double scale=0;
 std::vector<Complex> original,a;
 if(!readHermitian(input,eo,n,scale,original,a))return false;
 if(scale==0)scale=1;
 std::vector<double> sortedValues;std::vector<Complex> v;
 if(!jacobiHermitian(n,a,sortedValues,v))return false;
 result.size=n;result.values.resize(n);result.vectors.resize(n*n);
 for(size_t j=0;j<n;++j) {
  const double lambda=sortedValues[j];
  result.values[j]=lambda*scale;
  if(!std::isfinite(result.values[j]) || (lambda!=0 && result.values[j]==0))
   return fail("Hermitian eigenvalue is outside double precision range.");
  double residual=0;size_t pivot=0;
  for(size_t r=0;r<n;++r) {
   Complex av=0;for(size_t c=0;c<n;++c)av+=original[r*n+c]*v[c*n+j];
   residual+=std::norm(av-lambda*v[r*n+j]);
   if(std::abs(v[r*n+j])>std::abs(v[pivot*n+j]))pivot=r;
  }
  if(!std::isfinite(residual) || std::sqrt(residual)>1e-10)
   return fail("Hermitian eigensystem failed its scaled residual check.");
  const Complex phase=std::conj(v[pivot*n+j])/std::abs(v[pivot*n+j]);
  for(size_t r=0;r<n;++r)result.vectors[r*n+j]=v[r*n+j]*phase;
 }
 for(size_t p=0;p<n;++p)for(size_t q=0;q<n;++q) {
  Complex dot=0;for(size_t r=0;r<n;++r)dot+=std::conj(result.vectors[r*n+p])*result.vectors[r*n+q];
  const double error=std::abs(dot-Complex(p==q ? 1 : 0));
  if(!std::isfinite(error) || error>1e-10)return fail("Hermitian eigensystem failed its orthonormality check.");
 }
 return true;
}
bool generalizedDiagonalize(const MathStructure &hInput,const MathStructure &sInput,bool regularized,double tol,const EvaluationOptions &eo,GeneralizedEigensystem &result) {
 if(regularized && (!std::isfinite(tol) || tol<=0 || tol>=1))
  return fail("Generalized Hermitian regularization threshold must lie strictly between 0 and 1.");
 size_t n=0,sn=0;double hScale=0,sScale=0;
 std::vector<Complex> hOrig,hSym,sOrig,sSym;
 if(!readHermitian(hInput,eo,n,hScale,hOrig,hSym))return false;
 if(!readHermitian(sInput,eo,sn,sScale,sOrig,sSym))return false;
 if(n!=sn)return fail("Generalized Hermitian eigensystems require matrices of identical dimension.");
 if(sScale==0)return fail("Generalized Hermitian eigensystems require a positive-definite overlap matrix.");
 if(hScale==0)hScale=1;
 std::vector<double> sValues;std::vector<Complex> sVectors;
 if(!jacobiHermitian(n,sSym,sValues,sVectors))return false;
 const double sMax=sValues.back(),sMin=sValues.front();
 if(!std::isfinite(sMax) || sMax<=0)
  return fail("Generalized Hermitian eigensystems require a positive-definite overlap matrix.");
 if(regularized) {
  if(sMin<-1e-12*sMax)
   return fail("Generalized Hermitian eigensystems require a positive-semidefinite overlap matrix.");
 } else {
  if(sMin<=1e-12*sMax)
   return fail("Generalized Hermitian eigensystems require a positive-definite overlap matrix.");
 }
 std::vector<size_t> kept;
 for(size_t j=0;j<n;++j) {
  if(!regularized || sValues[j]>=tol*sMax)kept.push_back(j);
 }
 if(kept.empty())
  return fail("Generalized Hermitian overlap matrix has no modes above the regularization threshold.");
 const size_t m=kept.size();
 const double minKeptRatio=sValues[kept.front()]/sMax;
 // Build scaled whitening matrix W_hat (n x m) such that W_hat^dagger S_hat W_hat = I_m.
 std::vector<Complex> wHat(n*m,0);
 for(size_t c=0;c<m;++c) {
  const double invSqrt=1.0/std::sqrt(sValues[kept[c]]);
  for(size_t r=0;r<n;++r)wHat[r*m+c]=sVectors[r*n+kept[c]]*invSqrt;
 }
 // Compute reduced Hermitian matrix H_red = W_hat^dagger H_hat W_hat (m x m).
 std::vector<Complex> hW(n*m,0);
 for(size_t r=0;r<n;++r)for(size_t c=0;c<m;++c) {
  Complex sum=0;for(size_t k=0;k<n;++k)sum+=hSym[r*n+k]*wHat[k*m+c];
  hW[r*m+c]=sum;
 }
 std::vector<Complex> hRed(m*m,0);
 double hRedScale=0;
 for(size_t r=0;r<m;++r)for(size_t c=0;c<m;++c) {
  Complex sum=0;for(size_t k=0;k<n;++k)sum+=std::conj(wHat[k*m+r])*hW[k*m+c];
  hRed[r*m+c]=sum;
  hRedScale=std::max(hRedScale,std::max(std::abs(sum.real()),std::abs(sum.imag())));
 }
 const double hRedDiv=hRedScale==0 ? 1.0 : hRedScale;
 std::vector<Complex> hRedHerm(m*m,0);
 for(size_t r=0;r<m;++r)for(size_t c=0;c<m;++c)
  hRedHerm[r*m+c]=(hRed[r*m+c]+std::conj(hRed[c*m+r]))/(2.0*hRedDiv);
 std::vector<double> redValues;std::vector<Complex> redVectors;
 if(!jacobiHermitian(m,hRedHerm,redValues,redVectors))return false;
 const double sInvSqrt=1.0/std::sqrt(sScale);
 if(!std::isfinite(sInvSqrt) || sInvSqrt==0)
  return fail("Overlap matrix scaling exceeds double precision range.");
 // Transform back to C = (1 / sqrt(sScale)) * W_hat * V (n x m) and C_hat = W_hat * V.
 result.rows=n;result.columns=m;
 result.values.resize(m);result.vectors.assign(n*m,0);
 std::vector<Complex> cHat(n*m,0);
 for(size_t j=0;j<m;++j) {
  const double gamma=redValues[j];
  const double lambda=gamma*hRedDiv*(hScale/sScale);
  if(!std::isfinite(lambda) || (gamma!=0 && hRedScale!=0 && lambda==0))
   return fail("Generalized Hermitian eigenvalue is outside double precision range.");
  result.values[j]=lambda;
  size_t pivot=0;
  for(size_t r=0;r<n;++r) {
   Complex sum=0;for(size_t k=0;k<m;++k)sum+=wHat[r*m+k]*redVectors[k*m+j];
   cHat[r*m+j]=sum;
   if(std::abs(sum)>std::abs(cHat[pivot*m+j]))pivot=r;
  }
  const double pivAbs=std::abs(cHat[pivot*m+j]);
  if(!std::isfinite(pivAbs) || pivAbs==0)
   return fail("Generalized Hermitian eigenvector vanished.");
  const Complex phase=std::conj(cHat[pivot*m+j])/pivAbs;
  for(size_t r=0;r<n;++r) {
   cHat[r*m+j]*=phase;
   result.vectors[r*m+j]=cHat[r*m+j]*sInvSqrt;
   if(!std::isfinite(result.vectors[r*m+j].real()) || !std::isfinite(result.vectors[r*m+j].imag()))
    return fail("Generalized Hermitian eigenvector is outside double precision range.");
  }
 }
 // Verify S-orthonormality: cHat_p^dagger S_hat cHat_q = delta_pq.
 const double orthoTol=std::min(1e-4,std::max(1e-7,1e-11/minKeptRatio));
 for(size_t p=0;p<m;++p)for(size_t q=0;q<m;++q) {
  Complex dot=0;
  for(size_t r=0;r<n;++r) {
   Complex sc=0;for(size_t c=0;c<n;++c)sc+=sSym[r*n+c]*cHat[c*m+q];
   dot+=std::conj(cHat[r*m+p])*sc;
  }
  const double err=std::abs(dot-Complex(p==q ? 1.0 : 0.0));
  if(!std::isfinite(err) || err>orthoTol)
   return fail("Generalized Hermitian eigensystem failed its S-orthonormality check.");
 }
 // Verify projected residual ||W_hat^dagger (H_hat cHat_j - mu_j S_hat cHat_j)||_2.
 const double resTol=std::min(1e-4,std::max(1e-7,1e-11/minKeptRatio));
 for(size_t j=0;j<m;++j) {
  const double mu=redValues[j]*hRedDiv;
  std::vector<Complex> diff(n,0);
  for(size_t r=0;r<n;++r) {
   Complex hc=0,sc=0;
   for(size_t c=0;c<n;++c) {hc+=hSym[r*n+c]*cHat[c*m+j];sc+=sSym[r*n+c]*cHat[c*m+j];}
   diff[r]=hc-mu*sc;
  }
  double projNorm2=0;
  for(size_t p=0;p<m;++p) {
   Complex wp=0;for(size_t r=0;r<n;++r)wp+=std::conj(wHat[r*m+p])*diff[r];
   projNorm2+=std::norm(wp);
  }
  const double scaleBound=std::max(1.0,std::abs(redValues[j]))*hRedDiv;
  if(!std::isfinite(projNorm2) || std::sqrt(projNorm2)/scaleBound>resTol)
   return fail("Generalized Hermitian eigensystem failed its projected residual check.");
 }
 return true;
}
class HermitianEigenFunction: public MathFunction {
 bool vectors;
 public:
 HermitianEigenFunction(const char *name,bool eigenvectors):MathFunction(name,1),vectors(eigenvectors) {}
 ExpressionItem *copy() const {return new HermitianEigenFunction(*this);}
 bool preservesSingletonMatrix() const {return true;}
 int calculate(MathStructure &out,const MathStructure &raw,const EvaluationOptions &eo) {
  MathStructure input=raw[0];input.eval(eo);Eigensystem eig;
  if(!diagonalize(input,eo,eig))return 0;
  out.clearMatrix();out.resizeMatrix(eig.size,vectors ? eig.size : 1,m_zero);
  for(size_t r=0;r<eig.size;++r)for(size_t c=0;c<(vectors ? eig.size : 1);++c) {
   const Complex value=vectors ? eig.vectors[r*eig.size+c] : Complex(eig.values[r]);
   Number re,im;re.setFloat(value.real());im.setFloat(value.imag());re.setImaginaryPart(im);
   re.setApproximate(true);re.setPrecision(12);*out.getElement(r+1,c+1)=re;
  }
  out.setApproximate(true,true);return 1;
 }
};
class GeneralizedHermitianEigenFunction: public MathFunction {
 bool vectors,regularized;
 public:
 GeneralizedHermitianEigenFunction(const char *name,bool eigenvectors,bool reg):MathFunction(name,reg ? 3 : 2),vectors(eigenvectors),regularized(reg) {}
 ExpressionItem *copy() const {return new GeneralizedHermitianEigenFunction(*this);}
 bool preservesSingletonMatrix() const {return true;}
 int calculate(MathStructure &out,const MathStructure &raw,const EvaluationOptions &eo) {
  MathStructure hInput=raw[0],sInput=raw[1];hInput.eval(eo);sInput.eval(eo);
  double tol=0;
  if(regularized) {
   MathStructure tInput=raw[2];EvaluationOptions num=eo;num.approximation=APPROXIMATION_APPROXIMATE;tInput.eval(num);
   if(!tInput.isNumber() || tInput.number().isUndefined() || tInput.number().isInfinite(false) ||
      !tInput.number().imaginaryPart().isZero() || !finitePart(tInput.number().realPart(),tol))
    return fail("Generalized Hermitian regularization threshold must lie strictly between 0 and 1.");
  }
  GeneralizedEigensystem eig;
  if(!generalizedDiagonalize(hInput,sInput,regularized,tol,eo,eig))return 0;
  const size_t outRows=vectors ? eig.rows : eig.columns;
  const size_t outCols=vectors ? eig.columns : 1;
  out.clearMatrix();out.resizeMatrix(outRows,outCols,m_zero);
  for(size_t r=0;r<outRows;++r)for(size_t c=0;c<outCols;++c) {
   const Complex value=vectors ? eig.vectors[r*eig.columns+c] : Complex(eig.values[r]);
   Number re,im;re.setFloat(value.real());im.setFloat(value.imag());re.setImaginaryPart(im);
   re.setApproximate(true);re.setPrecision(12);*out.getElement(r+1,c+1)=re;
  }
  out.setApproximate(true,true);return 1;
 }
};
}
void registerQuantumEigensystem(Calculator &calculator) {
 calculator.addFunction(new HermitianEigenFunction("qheigenvalues",false));
 calculator.addFunction(new HermitianEigenFunction("qheigenvectors",true));
 calculator.addFunction(new GeneralizedHermitianEigenFunction("qhgeigenvalues",false,false));
 calculator.addFunction(new GeneralizedHermitianEigenFunction("qhgeigenvectors",true,false));
 calculator.addFunction(new GeneralizedHermitianEigenFunction("qhgeigenvaluesreg",false,true));
 calculator.addFunction(new GeneralizedHermitianEigenFunction("qhgeigenvectorsreg",true,true));
}
