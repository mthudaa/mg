#include "Vsar4.h"
#include "verilated.h"
#include <iostream>
int main(int argc,char**argv) {
    Verilated::commandArgs(argc,argv);
    Vsar4 dut;
    unsigned cycles,start,cmp,reset;
    while(std::cin>>cycles>>start>>cmp>>reset) {
        if(cycles>65536) return 2;
        dut.start=start;dut.cmp=cmp;dut.rst_n=reset;
        for(unsigned i=0;i<cycles;i++) {
            dut.clk=0;dut.eval();dut.clk=1;dut.eval();
        }
        std::cout<<unsigned(dut.trial)<<" "<<unsigned(dut.sample)<<" "
                 <<unsigned(dut.data)<<" "<<unsigned(dut.ready)<<" "
                 <<unsigned(dut.busy)<<" "<<unsigned(dut.done)<<std::endl;
    }
    dut.final();return 0;
}
