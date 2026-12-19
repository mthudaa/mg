module sar_tb;
    reg clk=0,rst_n=0,start=0;
    always #500 clk=~clk;
    wire busy,done,ready,sample;
    wire [3:0] trial,data;
    integer vin_code=0;
    wire cmp=(vin_code>=int'(trial));
    sar4 dut(.*);
    integer k,cycles;
    initial begin
      #100;rst_n=1;
      start=1;repeat(3) @(negedge clk);start=0;
      assert(!busy && !done) else $fatal(1,"converted before reference ready");
      wait(ready);@(negedge clk);
      for(k=0;k<16;k=k+1) begin
        vin_code=k;start=1;@(negedge clk);start=0;
        cycles=0;
        while(busy) begin
          @(negedge clk);cycles=cycles+1;
          if(cycles==10)start=1;
          if(cycles==11)start=0;
          if(cycles>640)$fatal(1,"ADC timeout");
        end
        assert(done && int'(data)==k) else $fatal(1,"ADC code %0d got %0d",k,data);
        repeat(5)@(negedge clk);
        assert(done && int'(data)==k) else $fatal(1,"sticky result lost");
      end
      start=1;@(negedge clk);start=0;repeat(50)@(negedge clk);
      rst_n=0;#1;
      assert(!busy && !done && data==0 && !sample) else $fatal(1,"reset during conversion");
      $display("16 ADC codes PASS; busy/reset/startup/latency PASS");$finish;
    end
endmodule
