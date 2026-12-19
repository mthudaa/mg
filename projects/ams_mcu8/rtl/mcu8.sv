module mcu8(input wire clk,rst_n,
            output wire [7:0] rom_addr,input wire [15:0] rom_data,
            input wire [7:0] gpio_in,output reg [7:0] gpio_out,gpio_oe,
            input wire adc_busy,adc_done,adc_ready,input wire [3:0] adc_data,
            output reg adc_start,output reg [3:0] dac_data,
            output wire halted,fault);
    reg reset_meta,reset_sync;
    always @(posedge clk or negedge rst_n)
      if(!rst_n) begin reset_meta<=0;reset_sync<=0;end
      else begin reset_meta<=1;reset_sync<=reset_meta;end
    wire [7:0] address,wdata;
    wire we;
    reg [7:0] rdata;
    reg [7:0] ram[0:63];
    integer i;
    cpu8 cpu(.clk(clk),.rst_n(reset_sync),.rom_addr(rom_addr),.rom_data(rom_data),
             .data_addr(address),.data_wdata(wdata),.data_we(we),.data_rdata(rdata),
             .halted(halted),.fault(fault));
    always @* begin
      rdata=0;
      if(address<64) rdata=ram[address[5:0]];
      else case(address)
        8'hf0:rdata=gpio_in;
        8'hf1:rdata=gpio_out;
        8'hf2:rdata=gpio_oe;
        8'hf4:rdata={5'b0,adc_ready,adc_done,adc_busy};
        8'hf5:rdata={4'b0,adc_data};
        8'hf6:rdata={4'b0,dac_data};
        default:rdata=0;
      endcase
    end
    always @(posedge clk or negedge reset_sync) begin
      if(!reset_sync) begin
        gpio_out<=0;gpio_oe<=0;dac_data<=0;adc_start<=0;
        for(i=0;i<64;i=i+1) ram[i]<=0;
      end else begin
        adc_start<=0;
        if(we) begin
          if(address<64) ram[address[5:0]]<=wdata;
          else case(address)
            8'hf1:gpio_out<=wdata;
            8'hf2:gpio_oe<=wdata;
            8'hf3:adc_start<=wdata[0] && adc_ready && !adc_busy;
            8'hf6:dac_data<=wdata[3:0];
            default: ;
          endcase
        end
      end
    end
endmodule
