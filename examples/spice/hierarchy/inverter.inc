.subckt inv I O vdd vss params: w0=1u
Mp O I vdd vdd pch W={2*w0} L=0.5u nf=2
Mn O I vss vss nch W=w0 L=0.5u nf=1
.ends inv
