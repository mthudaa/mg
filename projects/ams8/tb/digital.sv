`timescale 1ns/1ps
module digital;
    reg clk=0, rst_n=1, start=0;
    always #50 clk=~clk;
    reg [7:0] data;
    wire [7:0] trial,result,code,parallel;
    wire busy,done,tx,ready,valid,feedback;
    reg [4:0] divisor=2;
    sar8 adc(clk,rst_n,start,data>=trial,trial,result,busy,done);
    dac8 dac(clk,rst_n,start,data,code);
    pll_divider divider(clk,rst_n,divisor,feedback);
    serializer8 ser(clk,rst_n,data,tx,ready);
    deserializer8 des(clk,rst_n,tx,parallel,valid);
    integer i,j;
    reg [14:0] prbs=15'h53ab;
    initial begin
        #1 rst_n=0; #12 rst_n=1;
        for(i=0;i<256;i=i+1) begin
            data=i; start=1; @(posedge clk); #1 start=0;
            repeat(8) @(posedge clk);
            #1 if(done!==1 || result!==data || code!==data) $fatal(1,"conversion %d",i);
        end
        $display("Converters RTL PASS 256 codes");
        for(i=2;i<=20;i=i+1) begin
            rst_n=0; divisor=i; #2 rst_n=1;
            for(j=1;j<=4*i;j=j+1) begin
                @(posedge clk); #1;
                if(feedback!==(j%i==0)) $fatal(1,"divider %d",i);
            end
        end
        $display("PLL divider RTL PASS 2..20");
        rst_n=0; @(negedge clk); #2 rst_n=1;
        for(i=0;i<12500;i=i+1) begin
            if(ready!==1) $fatal(1,"TX alignment");
            for(j=0;j<8;j=j+1) begin
                data[j]=prbs[14];
                prbs={prbs[13:0],prbs[14]^prbs[13]};
            end
            repeat(8) @(negedge clk);
            #1 if(valid!==1 || parallel!==data) $fatal(1,"loopback %d",i);
        end
        $display("SERDES RTL PASS 100000 bits");
        $finish;
    end
endmodule
